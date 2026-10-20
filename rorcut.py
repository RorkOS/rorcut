#!/usr/bin/env python3
import argparse
import os
import sys
import shutil
import tempfile
import subprocess
import logging
import re
from pathlib import Path
from typing import List, Set, Dict, Tuple
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

VERSION = "1.0.0"
VERSION_TEXT = f"rorcut v{VERSION}\nCopyright (C) 2026 Rorka900\nLicense AGPLv3+"

DEFAULT_TMPDIR = "/var/tmp"
COMPRESSORS = {
    "gzip": ["pigz", "-9", "-n", "-T", "-R"],
    "lz4":  ["lz4", "-l", "-9"],
    "zstd": ["zstd", "-15", "-q", "-T0"],
    "xz":   ["xz", "--check=crc32", "--lzma2=dict=1MiB", "-T0"],
}

_fs_lock = threading.RLock()

STANDALONE_FALLBACK_UTILS = [
    "sh", "bash",
    "mount", "umount", "switch_root", "mkdir", "sleep", "echo",
    "cat", "cp", "ls", "ln", "rm", "mknod", "readlink", "dirname", "basename",
    "grep", "sed", "tr", "cut", "head", "tail", "od", "dmesg", "tee",
    "blkid", "findfs", "losetup", "dd",
    "kmod", "zstd",
    "chown", "chmod",
]

HOST_UTILS = [
    "/usr/bin/switch_root",
    "/usr/bin/mount",
    "/usr/bin/umount",
    "/usr/bin/blkid",
    "/usr/bin/findfs",
    "/usr/bin/bash",
    "/usr/bin/dash",
    "/usr/bin/sh",
    "/usr/bin/sleep",
    "/usr/bin/echo",
    "/usr/bin/mkdir",
    "/usr/bin/cp",
    "/usr/bin/ls",
    "/usr/bin/ln",
    "/usr/bin/rm",
    "/usr/bin/grep",
    "/usr/bin/tr",
    "/usr/bin/cut",
    "/usr/bin/head",
    "/usr/bin/tail",
    "/usr/bin/sed",
    "/usr/bin/dmesg",
    "/usr/bin/kmod",
    "/usr/bin/find",
    "/usr/bin/od",
    "/usr/bin/xxd",
    "/usr/bin/zstd",
    "/usr/bin/mknod",
    "/usr/bin/readlink",
    "/usr/bin/dirname",
    "/usr/bin/losetup",
    "/usr/bin/dd",
    "/usr/bin/chown",
    "/usr/bin/chmod",
]

KMOD_APPLETS = [
    "modprobe", "insmod", "rmmod",
    "lsmod", "depmod", "modinfo",
]

KMOD_CANDIDATES = [
    "/usr/bin/kmod",
    "/bin/kmod",
    "/sbin/kmod",
]

DISK_MODULES = [
    "loop", "dm-mod",
    "ahci", "ata_piix", "ata_generic",
    "nvme", "nvme_core",
    "virtio_blk", "virtio_pci", "virtio_scsi",
    "sd_mod", "sr_mod",
    "usb_storage", "uas",
    "xhci_hcd", "xhci_pci", "ehci_hcd", "ehci_pci", "ohci_hcd", "ohci_pci", "uhci_hcd",
    "isofs", "squashfs", "overlay",
    "fat", "vfat", "exfat", "ntfs3", "ext4",
    "nls_cp437", "nls_iso8859-1",
    "e1000e", "e1000", "virtio_net", "r8169",
    "virtio-gpu", "bochs", "cirrus",
]

SQUASHFS_CANDIDATES = [
    "rootfs.squashfs",
    "boot/rootfs.squashfs",
    "system.squashfs",
    "root.squashfs",
]

def run_command(cmd: List[str], **kwargs):
    logging.debug(f"Running: {cmd}")
    return subprocess.run(cmd, **kwargs)

def get_kernel_version() -> str:
    return os.uname().release

def _kernel_version_key(v: str):
    return [int(text) if text.isdigit() else text.lower()
            for text in re.split(r'([0-9]+)', v)]

def _strip_ko_ext(name: str) -> str:
    for ext in (".ko.zst", ".ko.xz", ".ko.gz", ".ko"):
        if name.endswith(ext):
            return name[:-len(ext)]
    return name

def _strip_sysroot(path: str, sysroot: str) -> str:
    if not sysroot:
        return path.lstrip('/')
    sysroot_norm = sysroot.rstrip('/')
    if path == sysroot_norm:
        return '/'
    prefix = sysroot_norm + '/'
    if path.startswith(prefix):
        return '/' + path[len(prefix):]
    return path

def _run_ldd_in_sysroot(binary_path: str, sysroot: str) -> List[str]:
    if not sysroot:
        return []
    if not binary_path.startswith(sysroot):
        return []
    rel_path = binary_path[len(sysroot):].lstrip('/')
    if not rel_path:
        return []
    try:
        cmd = ["chroot", sysroot, "ldd", "/" + rel_path]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if out.returncode != 0:
            logging.warning(f"ldd inside sysroot failed: {out.stderr}")
            return []
        libs = []
        for line in out.stdout.splitlines():
            line = line.strip()
            lib_path = None
            if "=>" in line:
                right = line.split("=>", 1)[1].strip()
                if right and not right.startswith("not found") and not right.startswith("("):
                    lib_path = right.split()[0]
            elif line.startswith("/"):
                lib_path = line.split()[0]
            if lib_path and lib_path.startswith('/'):
                full = os.path.join(sysroot, lib_path.lstrip('/'))
                if os.path.exists(full):
                    libs.append(full)
        return libs
    except Exception as e:
        logging.warning(f"Failed to run ldd in chroot: {e}")
        return []

def _get_elf_dependencies(elf_path: str, sysroot: str) -> List[str]:
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    result = subprocess.run(
        ["readelf", "-d", elf_path],
        capture_output=True, text=True, env=env
    )
    needed_pattern = re.compile(r"NEEDED.*\[(.*)\]")
    libs = []
    search_dirs = ["usr/lib", "usr/lib64", "lib", "lib64"]
    for line in result.stdout.splitlines():
        match = needed_pattern.search(line)
        if match:
            libname = match.group(1)
            for search_dir in search_dirs:
                found = False
                for root, dirs, files in os.walk(os.path.join(sysroot, search_dir)):
                    if libname in files:
                        lib_path = os.path.join(root, libname)
                        libs.append(lib_path)
                        found = True
                        break
                if found:
                    break
    return libs

def _get_elf_interpreter(elf_path: str) -> str:
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    result = subprocess.run(
        ["readelf", "-l", elf_path],
        capture_output=True, text=True, env=env
    )
    interpreter_pattern = re.compile(r"Requesting program interpreter: (.+?)\]")
    for line in result.stdout.splitlines():
        match = interpreter_pattern.search(line)
        if match:
            return match.group(1).strip()
    return ""

def _copy_file_to_initramfs(src_real: str, initdir: str, sysroot: str = "", _visited: set = None):
    with _fs_lock:
        if not os.path.exists(src_real) and not os.path.islink(src_real):
            logging.warning(f"  skip (not found): {src_real}")
            return
        dest_rel = _strip_sysroot(src_real, sysroot)
        if not dest_rel:
            return
        dest = os.path.join(initdir, dest_rel.lstrip("/"))
        if os.path.lexists(dest):
            return
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.islink(src_real):
            link_target = os.readlink(src_real)
            if os.path.isabs(link_target):
                real_dest_dir = os.path.realpath(os.path.dirname(dest))
                real_initdir = os.path.realpath(initdir)
                logical_parent = "/" + os.path.relpath(real_dest_dir, real_initdir).lstrip("/")
                link_rel = os.path.relpath(link_target, logical_parent)
            else:
                link_rel = link_target
            if os.path.lexists(dest):
                os.remove(dest)
            os.symlink(link_rel, dest)
            logging.debug(f"  symlink: {dest} -> {link_rel}")
            if os.path.isabs(link_target) and sysroot:
                real_target = os.path.normpath(
                    os.path.join(sysroot, link_target.lstrip("/"))
                )
            else:
                real_target = (
                    os.path.normpath(
                        os.path.join(os.path.dirname(src_real), link_target)
                    )
                    if not os.path.isabs(link_target)
                    else link_target
                )
            if os.path.isfile(real_target) or os.path.islink(real_target):
                if _visited is None:
                    _visited = set()
                target_norm = os.path.normpath(real_target)
                if target_norm in _visited:
                    logging.debug(f"  skip (cycle detected): {real_target}")
                    return
                _visited.add(target_norm)
                _copy_file_to_initramfs(real_target, initdir, sysroot, _visited)
        else:
            try:
                shutil.copy2(src_real, dest)
            except shutil.SameFileError:
                logging.debug(f"  skip same file: {src_real} -> {dest}")
                return
            os.chmod(dest, os.stat(src_real).st_mode)
            logging.debug(f"  copy: {src_real} -> {dest}")

def _install_binary_with_libs(binary_path: str, initdir: str, sysroot: str = ""):
    if not os.path.isfile(binary_path) and not os.path.islink(binary_path):
        raise FileNotFoundError(f"Binary not found: {binary_path}")
    logging.info(f"Installing binary: {binary_path}")
    _copy_file_to_initramfs(binary_path, initdir, sysroot)

    inside_sysroot = bool(sysroot and binary_path.startswith(sysroot))
    if inside_sysroot:
        lib_paths = _run_ldd_in_sysroot(binary_path, sysroot)
        if not lib_paths:
            queue = [binary_path]
            visited = set()
            lib_paths = []
            while queue:
                curr = queue.pop(0)
                deps = _get_elf_dependencies(curr, sysroot)
                for dep in deps:
                    real_dep = os.path.realpath(dep)
                    if real_dep not in visited:
                        visited.add(real_dep)
                        lib_paths.append(dep)
                        if dep != real_dep:
                            lib_paths.append(real_dep)
                        queue.append(real_dep)
        for lib_path in lib_paths:
            if lib_path and os.path.exists(lib_path):
                logging.info(f"  lib (from sysroot): {lib_path}")
                _copy_file_to_initramfs(lib_path, initdir, sysroot)
                real = os.path.realpath(lib_path)
                if real != lib_path and os.path.isfile(real):
                    _copy_file_to_initramfs(real, initdir, sysroot)
        _install_elf_interpreter(binary_path, initdir, sysroot)
    else:
        try:
            out = subprocess.run(
                ["ldd", binary_path],
                capture_output=True, text=True, timeout=15,
            )
        except Exception as e:
            logging.warning(f"ldd failed for {binary_path}: {e}")
            return
        for line in out.stdout.splitlines():
            line = line.strip()
            lib_path = ""
            if "=>" in line:
                right = line.split("=>", 1)[1].strip()
                if right and not right.startswith("not found") and not right.startswith("("):
                    lib_path = right.split()[0]
            elif line.startswith("/"):
                lib_path = line.split()[0]
            if lib_path and os.path.exists(lib_path):
                logging.info(f"  lib (host): {lib_path}")
                _copy_file_to_initramfs(lib_path, initdir, sysroot="")
                real = os.path.realpath(lib_path)
                if real != lib_path and os.path.isfile(real) and real != lib_path:
                    _copy_file_to_initramfs(real, initdir, sysroot="")
        _install_elf_interpreter(binary_path, initdir)

def _install_elf_interpreter(binary_path: str, initdir: str, sysroot: str = ""):
    interp = _get_elf_interpreter(binary_path)
    if not interp:
        return
    interp_src = os.path.join(sysroot, interp.lstrip("/")) if sysroot else interp
    if os.path.exists(interp_src) or os.path.islink(interp_src):
        logging.info(f"  ELF interpreter: {interp_src}")
        _copy_file_to_initramfs(interp_src, initdir, sysroot)
        real = os.path.realpath(interp_src)
        if real != interp_src and os.path.isfile(real):
            _copy_file_to_initramfs(real, initdir, sysroot)

def _install_binaries_parallel(binaries: List[str], initdir: str, sysroot: str = "", max_workers: int = 8) -> Tuple[List[str], List[Tuple[str, Exception]]]:
    installed = []
    failed = []

    def _worker(bin_path: str):
        try:
            _install_binary_with_libs(bin_path, initdir, sysroot)
            return (bin_path, True, None)
        except Exception as exc:
            return (bin_path, False, exc)

    unique_bins = list(dict.fromkeys(binaries))
    workers = min(max_workers, len(unique_bins)) if unique_bins else 1

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(_worker, b): b for b in unique_bins}
        for future in as_completed(futures):
            bin_path, success, err = future.result()
            if success:
                installed.append(bin_path)
            else:
                failed.append((bin_path, err))
                logging.warning(f"Failed to install {bin_path}: {err}")

    return installed, failed

def _make_symlink(link: Path, target: str):
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to(target)
    logging.debug(f"  symlink: {link} -> {target}")

def _find_rcpio() -> str:
    script_dir = Path(__file__).parent.resolve()
    candidates = [
        str(script_dir / "rcpio"),
        str(script_dir / "target/release/rcpio"),
        shutil.which("rcpio"),
        "/usr/bin/rcpio",
        "/usr/local/bin/rcpio",
    ]
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return ""

def _find_kmod(sysroot: str = "") -> str:
    for candidate in KMOD_CANDIDATES:
        real = (
            os.path.join(sysroot, candidate.lstrip("/"))
            if sysroot else candidate
        )
        if os.path.isfile(real) or os.path.islink(real):
            return real
    if not sysroot:
        found = shutil.which("kmod")
        if found:
            return found
    return ""

def _enforce_kmod_symlinks(initdir: Path):
    kmod_bin = initdir / "usr/bin/kmod"
    if not kmod_bin.exists() and not kmod_bin.is_symlink():
        logging.warning("[kmod] usr/bin/kmod not found")
        return
    
    for applet in KMOD_APPLETS:
        link = initdir / "usr/bin" / applet
        if link.exists() or link.is_symlink():
            link.unlink()
        link.symlink_to("kmod")
        logging.debug(f"  [kmod] override: /usr/bin/{applet} -> kmod")
        
        for legacy_dir in ["usr/sbin"]:
            legacy_link = initdir / legacy_dir / applet
            if legacy_link.exists() or legacy_link.is_symlink():
                legacy_link.unlink()
            legacy_link.parent.mkdir(parents=True, exist_ok=True)
            legacy_link.symlink_to("../bin/" + applet)
        
    logging.info(f"  [kmod] symlinks enforced for {', '.join(KMOD_APPLETS)}")

class Config:
    def __init__(self):
        self.kernel = ""
        self.outfile = ""
        self.tmpdir = DEFAULT_TMPDIR
        self.hostonly = False
        self.reproducible = False
        self.force = False
        self.keep = False
        self.debug = False
        self.verbose = False
        self.no_kernel = False
        self.regenerate_all = False
        self.drivers: List[str] = []
        self.add_drivers: List[str] = []
        self.force_drivers: List[str] = []
        self.filesystems: List[str] = []
        self.install_items: List[str] = []
        self.fw_dir: List[str] = []
        self.drivers_dir = ""
        self.compress = "gzip"
        self.early_microcode = True
        self.ro_mnt = False
        self.sysroot = ""
        self.init_path = "/sbin/init"
        self.target_type = "normal"
        self.overlay: bool | None = None
        self.overlay_upper = "/overlay/upper"
        self.overlay_work  = "/overlay/work"
        self.toram: bool = False
        self.base_utils = "busybox"
        self.base_utils_path = ""
        self.udev_impl = "udevd"
        self.use_kmod: bool = False
        self.host_utils: bool = False
        self.dry_run = False
        self.list_content = None
        self.cpio = "rcpio"

    def parse_args(self, args=None):
        parser = argparse.ArgumentParser(
            description="rorcut - initramfs builder"
        )
        parser.add_argument("outfile", nargs="?")
        parser.add_argument("kernel_ver", nargs="?")
        parser.add_argument("-V", "--version", action="store_true")
        parser.add_argument("-f", "--force", action="store_true")
        parser.add_argument("-v", "--verbose", action="store_true")
        parser.add_argument("--debug", action="store_true")
        parser.add_argument("-H", "--hostonly", action="store_true")
        parser.add_argument("-N", "--no-hostonly",
                            dest="hostonly", action="store_false")
        parser.add_argument("--reproducible", action="store_true")
        parser.add_argument("--keep", action="store_true")
        parser.add_argument("-r", "--sysroot", dest="sysroot")
        parser.add_argument("--tmpdir")
        parser.add_argument("-d", "--drivers", nargs="*")
        parser.add_argument("--add-drivers", nargs="*")
        parser.add_argument("--force-drivers", nargs="*")
        parser.add_argument("--filesystems", nargs="*")
        parser.add_argument("-I", "--install", nargs="*",
                            dest="install_items")
        parser.add_argument("--fwdir", nargs="*", dest="fw_dir")
        parser.add_argument("--kmoddir", dest="drivers_dir")
        parser.add_argument("--compress")
        parser.add_argument("--early-microcode",
                            action="store_true", default=True)
        parser.add_argument("--no-early-microcode",
                            dest="early_microcode", action="store_false")
        parser.add_argument("--ro-mnt",
                            action="store_true", dest="ro_mnt")
        parser.add_argument("--no-kernel", action="store_true")
        parser.add_argument("--regenerate-all", action="store_true")
        parser.add_argument("--init", default="/sbin/init")
        parser.add_argument("-t", "--target", dest="target_type",
                            choices=["normal", "live"])
        parser.add_argument("--toram", dest="toram", action="store_true", default=None)
        parser.add_argument("--no-toram", dest="toram", action="store_false")
        parser.add_argument(
            "--overlay",
            dest="overlay",
            action="store_true",
            default=None,
        )
        parser.add_argument(
            "--no-overlay",
            dest="overlay",
            action="store_false",
        )
        parser.add_argument(
            "--overlay-upper",
            dest="overlay_upper",
            default=None,
            metavar="DIR",
        )
        parser.add_argument(
            "--overlay-work",
            dest="overlay_work",
            default=None,
            metavar="DIR",
        )
        parser.add_argument("--base-utils",
                            choices=["busybox", "toybox"])
        parser.add_argument("--base-utils-path")
        parser.add_argument("--udev", dest="udev_impl_arg",
                            choices=["udevd", "eudev", "mdev"])
        parser.add_argument("--kmod", dest="use_kmod",
                            action="store_true", default=False)
        parser.add_argument(
            "--host-utils",
            dest="host_utils",
            action="store_true",
            default=False,
        )
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument(
            "--cpio",
            dest="cpio",
            default="rcpio",
            choices=["rcpio", "cpio"],
            help="cpio packing tool to use: rcpio (default) or cpio",
        )
        parser.add_argument("--list-content",
                            nargs="?", const="", metavar="IMAGE")
        parsed = parser.parse_args(args)

        if parsed.version:
            print(VERSION_TEXT)
            sys.exit(0)

        for k, v in vars(parsed).items():
            if v is not None and hasattr(self, k):
                setattr(self, k, v)

        if parsed.kernel_ver:
            self.kernel = parsed.kernel_ver
        if not self.kernel:
            self.kernel = get_kernel_version()

        if parsed.outfile:
            self.outfile = parsed.outfile
        if not self.outfile:
            self.outfile = f"/boot/initramfs-{self.kernel}.img"

        if self.sysroot:
            self.sysroot = os.path.realpath(self.sysroot)

        if self.debug:
            logging.getLogger().setLevel(logging.DEBUG)
        elif self.verbose:
            logging.getLogger().setLevel(logging.INFO)

        if self.host_utils:
            self.use_kmod = True

        if not self.use_kmod and _find_kmod(self.sysroot):
            logging.debug("kmod found — enabling automatically")
            self.use_kmod = True

        if self.overlay is None:
            self.overlay = (self.target_type == "live")
        if parsed.overlay_upper is not None:
            self.overlay_upper = parsed.overlay_upper
        if parsed.overlay_work is not None:
            self.overlay_work = parsed.overlay_work

        if parsed.udev_impl_arg is not None:
            self.udev_impl = parsed.udev_impl_arg

class ImageBuilder:
    def __init__(self, config: Config):
        self.config = config
        self.tmpdir = Path(
            tempfile.mkdtemp(prefix="rorcut.", dir=config.tmpdir)
        )
        self.initdir = self.tmpdir / "initramfs"
        self.early_cpio_dir = self.tmpdir / "earlycpio"
        self.outfile_final = config.outfile
        self._kmod_installed: bool = False

    def setup_directories(self):
        self.initdir.mkdir(parents=True, exist_ok=True)
        (self.early_cpio_dir / "d").mkdir(parents=True, exist_ok=True)
        for d in [
            "dev", "proc", "sys", "run", "tmp", "etc", "root",
            "var/tmp",
            "usr/bin", "usr/sbin",
            "usr/lib",
            "usr/lib64",
            "usr/lib/systemd",
            "sysroot",
            "mnt/medium",
            "mnt/squashfs",
            "mnt/upper",
            "overlay/upper",
            "overlay/work",
        ]:
            (self.initdir / d).mkdir(parents=True, exist_ok=True)
        for link_name, target in [
            ("bin",     "usr/bin"),
            ("sbin",    "usr/sbin"),
            ("lib",     "usr/lib"),
            ("lib64",   "usr/lib64"),
        ]:
            link_path = self.initdir / link_name
            if not link_path.exists() and not link_path.is_symlink():
                link_path.symlink_to(target)
                logging.debug(f"compat symlink: {link_path} -> {target}")

        os.chmod(self.initdir, 0o755)

    def _install_host_utils(self):
        logging.info("[host-utils] Installing host system utilities in parallel")
        sysroot = self.config.sysroot
        to_install = []
        missing = []
        for util_path in HOST_UTILS:
            real = (
                os.path.join(sysroot, util_path.lstrip("/"))
                if sysroot else util_path
            )
            if not os.path.isfile(real) and not os.path.islink(real):
                if not sysroot:
                    found = shutil.which(os.path.basename(util_path))
                    if found:
                        real = found
            if os.path.isfile(real) or os.path.islink(real):
                to_install.append(real)
            else:
                missing.append(util_path)

        installed, failed = _install_binaries_parallel(
            to_install, str(self.initdir), sysroot=self.config.sysroot, max_workers=8,
        )

        logging.info(
            f"[host-utils] Installed: {len(installed)}, "
            f"missing: {len(missing) + len(failed)}"
        )
        if missing:
            logging.debug(f"[host-utils] Missing: {', '.join(missing)}")

        sh_link = self.initdir / "usr/bin/sh"
        if sh_link.exists() or sh_link.is_symlink():
            sh_link.unlink()
        for sh_cand in ["dash", "bash", "toybox", "busybox"]:
            if (self.initdir / "usr/bin" / sh_cand).exists():
                sh_link.symlink_to(sh_cand)
                break

        _enforce_kmod_symlinks(self.initdir)
        self._kmod_installed = (self.initdir / "usr/bin/kmod").exists()

        if not self._kmod_installed:
            modprobe_cand = self._resolve_sysroot_path("/usr/bin/modprobe")
            if os.path.exists(modprobe_cand):
                _install_binary_with_libs(modprobe_cand, str(self.initdir), self.config.sysroot)
                logging.info(f"[modprobe] Installed fallback modprobe from {modprobe_cand}")

        self._install_busybox_fallback()

    def _install_busybox_fallback(self):
        bb_src = None
        sysroot = self.config.sysroot
        for p in ["/usr/bin/busybox", "/bin/busybox"]:
            rp = os.path.join(sysroot, p.lstrip("/")) if sysroot else p
            if os.path.exists(rp):
                bb_src = rp
                break
        if not bb_src:
            bb_src = shutil.which("busybox")
        if not bb_src:
            logging.warning("[busybox] not found, system utilities may be incomplete")
            return
        logging.info(f"[busybox] Installing fallback from {bb_src}")
        try:
            _install_binary_with_libs(
                bb_src, str(self.initdir), self.config.sysroot,
            )
        except Exception as e:
            logging.warning(f"[busybox] Failed to install: {e}")
            return
        dest = self.initdir / "usr/bin/busybox"
        if not dest.exists() and not dest.is_symlink():
            found = [p for p in self.initdir.rglob("busybox") if p.is_file()]
            if found:
                shutil.copy2(str(found[0]), str(dest))
        if dest.exists() or dest.is_symlink():
            needed_applets = {
                "mount", "umount", "switch_root", "mkdir", "sleep", "echo",
                "cat", "cp", "ls", "ln", "rm", "mknod", "readlink", "dirname", "basename",
                "grep", "sed", "tr", "cut", "head", "tail", "od", "dmesg", "tee",
                "blkid", "findfs", "losetup", "find", "sh", "kmod",
                "modprobe", "insmod", "rmmod", "lsmod", "depmod", "modinfo",
                "zstd", "dd", "env", "printf", "mdev", "chown", "chmod",
            }
            available_applets = set()
            try:
                cmd = ["chroot", sysroot, "/usr/bin/busybox", "--list"] if sysroot else [bb_src, "--list"]
                out = subprocess.run(
                    cmd,
                    capture_output=True, text=True, timeout=5,
                )
                if out.returncode == 0 and out.stdout.strip():
                    available_applets = set(out.stdout.strip().split())
                    logging.debug(f"[busybox] --list returned {len(available_applets)} applets")
                else:
                    out2 = subprocess.run([bb_src, "--list"], capture_output=True, text=True, timeout=5)
                    if out2.returncode == 0 and out2.stdout.strip():
                        available_applets = set(out2.stdout.strip().split())
                        logging.debug(f"[busybox] host --list returned {len(available_applets)} applets")
            except Exception as e:
                logging.debug(f"busybox --list failed: {e}")
            if not available_applets:
                logging.debug("[busybox] --list unavailable, assuming all needed applets exist")
                available_applets = needed_applets.copy()
            for applet in needed_applets:
                if applet in available_applets:
                    link = self.initdir / "usr/bin" / applet
                    if applet == "switch_root" or not (link.exists() or link.is_symlink()):
                        if link.exists() or link.is_symlink():
                            link.unlink()
                        link.symlink_to("busybox")
                        logging.debug(f"  [busybox] applet: {link} -> busybox")

    def _install_zstd(self):
        zstd_candidates = [
            "/usr/bin/zstd",
            "/bin/zstd",
        ]
        
        sysroot = self.config.sysroot
        zstd_src = None
        
        for candidate in zstd_candidates:
            real = (
                os.path.join(sysroot, candidate.lstrip("/"))
                if sysroot else candidate
            )
            if os.path.isfile(real) or os.path.islink(real):
                zstd_src = real
                break
        
        if not zstd_src and not sysroot:
            found = shutil.which("zstd")
            if found:
                zstd_src = found
        
        if not zstd_src:
            logging.warning("[zstd] not found - kmod may not load .ko.zst modules")
            return
        
        logging.info(f"[zstd] Installing from {zstd_src}")
        try:
            _install_binary_with_libs(
                zstd_src, str(self.initdir), self.config.sysroot,
            )
        except Exception as e:
            logging.warning(f"[zstd] Failed to install: {e}")

    def _install_kmod(self):
        kmod_src = _find_kmod(self.config.sysroot)
        if not kmod_src:
            logging.warning("kmod not found")
            self._kmod_installed = False
            return
        logging.info(f"[kmod] Installing from {kmod_src}")
        _install_binary_with_libs(
            kmod_src, str(self.initdir), self.config.sysroot,
        )
        kmod_in_init = self.initdir / "usr/bin/kmod"
        if not kmod_in_init.exists() and not kmod_in_init.is_symlink():
            found = [p for p in self.initdir.rglob("kmod") if p.is_file()]
            if found:
                kmod_in_init.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(found[0]), str(kmod_in_init))
            else:
                logging.warning("[kmod] binary not found in initramfs")
                self._kmod_installed = False
                return
        kmod_in_init.chmod(0o755)
        self._kmod_installed = True

        self._install_zstd()

        lib64_dir = self.initdir / "usr/lib64"
        lib_dir = self.initdir / "usr/lib"
        if lib64_dir.exists():
            lib_dir.mkdir(parents=True, exist_ok=True)
            for item in lib64_dir.iterdir():
                dest = lib_dir / item.name
                if not dest.exists():
                    if item.is_symlink():
                        target = os.readlink(item)
                        dest.symlink_to(target)
                    elif item.is_file():
                        shutil.copy2(item, dest)
                    logging.info(f"[kmod] mirrored {item.name} from /usr/lib64 to /usr/lib")

    def _install_base_utils(self):
        if self.config.host_utils:
            return
        util = self.config.base_utils
        search = ([self.config.base_utils_path]
                  if self.config.base_utils_path else [])
        if util == "busybox":
            search.extend([
                "/usr/bin/busybox", "/bin/busybox", "/sbin/busybox",
            ])
            name = "busybox"
        elif util == "toybox":
            search.extend([
                "/usr/bin/toybox", "/bin/toybox", "/sbin/toybox",
            ])
            name = "toybox"
        else:
            return
        src = None
        for p in search:
            rp = (os.path.join(self.config.sysroot, p.lstrip("/"))
                  if self.config.sysroot else p)
            if os.path.exists(rp):
                src = rp
                break
        if not src and not self.config.sysroot:
            found = shutil.which(name)
            if found:
                src = found
        if not src:
            logging.warning(
                f"{util} not found — falling back to copying individual utilities "
                f"with parallel dependency resolution"
            )
            self._install_standalone_utils_parallel()
            return
        logging.info(f"Installing {util} from {src}")
        _install_binary_with_libs(
            src, str(self.initdir), self.config.sysroot,
        )
        dest = None
        for candidate in [
            self.initdir / "usr/bin" / name,
            self.initdir / "usr/sbin" / name,
        ]:
            if candidate.exists():
                dest = candidate
                break
        if dest is None:
            logging.warning(f"{util} not found in initramfs after install")
            return
        dest.chmod(0o755)
        try:
            applet_list = []
            try:
                out = subprocess.run(
                    [src, "--list"],
                    capture_output=True, text=True, timeout=5,
                )
                if out.returncode == 0 and out.stdout.strip():
                    applet_list = out.stdout.strip().split()
            except Exception:
                pass

            if not applet_list and self.config.sysroot:
                try:
                    rel_src = _strip_sysroot(src, self.config.sysroot)
                    out = subprocess.run(
                        ["chroot", self.config.sysroot, rel_src, "--list"],
                        capture_output=True, text=True, timeout=5,
                    )
                    if out.returncode == 0 and out.stdout.strip():
                        applet_list = out.stdout.strip().split()
                except Exception:
                    pass

            if not applet_list:
                for cand in (Path(self.config.sysroot) / "usr/bin").iterdir():
                    if cand.is_symlink():
                        try:
                            if os.readlink(cand) == name:
                                applet_list.append(cand.name)
                        except Exception:
                            pass

            for applet in applet_list:
                link = self.initdir / "usr/bin" / applet
                if link.exists() or link.is_symlink():
                    continue
                link.symlink_to(name)
                logging.debug(f"  applet: {link} -> {name}")
        except Exception as e:
            logging.debug(f"{util} applet symlinks failed: {e}")
        sh = self.initdir / "usr/bin/sh"
        if not sh.exists() and not sh.is_symlink():
            sh.symlink_to(name)

    def _install_standalone_utils_parallel(self):
        sysroot = self.config.sysroot
        to_install = []
        missing = []

        for name in STANDALONE_FALLBACK_UTILS:
            found = None
            if sysroot:
                for candidate in [
                    f"/usr/bin/{name}", f"/bin/{name}",
                    f"/usr/sbin/{name}", f"/sbin/{name}",
                ]:
                    real = os.path.join(sysroot, candidate.lstrip("/"))
                    if os.path.isfile(real) or os.path.islink(real):
                        found = real
                        break
            if not found:
                which = shutil.which(name)
                if which and os.access(which, os.R_OK):
                    found = which
                elif which:
                    for alt in [f"/run/current-system/sw/bin/{name}", f"/usr/bin/{name}", f"/bin/{name}"]:
                        if os.path.isfile(alt) and os.access(alt, os.R_OK):
                            found = alt
                            break

            if found and os.access(found, os.R_OK):
                to_install.append(found)
            else:
                missing.append(name)

        logging.info(
            f"[fallback-utils] Resolving and installing {len(to_install)} utilities in parallel..."
        )
        installed, failed = _install_binaries_parallel(
            to_install, str(self.initdir), sysroot=sysroot, max_workers=8,
        )
        logging.info(
            f"[fallback-utils] Installed {len(installed)} utilities with dependencies "
            f"(failed: {len(failed)}, missing: {len(missing)})"
        )
        if missing:
            logging.debug(f"[fallback-utils] Not found on system: {', '.join(missing)}")

        usr_bin = self.initdir / "usr/bin"
        usr_bin.mkdir(parents=True, exist_ok=True)
        for name in STANDALONE_FALLBACK_UTILS:
            target = usr_bin / name
            if not target.exists() and not target.is_symlink():
                for found_path in self.initdir.glob(f"**/bin/{name}"):
                    if found_path != target and (found_path.is_file() or found_path.is_symlink()):
                        rel_target = os.path.relpath(found_path, usr_bin)
                        target.symlink_to(rel_target)
                        logging.debug(f"[fallback-utils] Symlink /usr/bin/{name} -> {rel_target}")
                        break

        sh_link = usr_bin / "sh"
        if not sh_link.exists() and not sh_link.is_symlink():
            for shell_name in ["bash", "dash", "ash", "zsh"]:
                target_shell = usr_bin / shell_name
                if target_shell.exists() or target_shell.is_symlink():
                    sh_link.symlink_to(shell_name)
                    logging.info(f"[fallback-utils] Created shell symlink /usr/bin/sh -> {shell_name}")
                    break

        shell_bin = None
        for shell_name in ("sh", "bash", "dash", "ash"):
            for found_path in (
                self.initdir / "usr" / "sbin" / shell_name,
                self.initdir / "usr" / "bin" / shell_name,
                self.initdir / "bin" / shell_name,
            ):
                if found_path.exists() or found_path.is_symlink():
                    shell_bin = found_path
                    break
            if shell_bin:
                break
        if shell_bin:
            for link_dir in (self.initdir / "bin", self.initdir / "usr" / "bin"):
                link_dir.mkdir(parents=True, exist_ok=True)
                link = link_dir / "sh"
                if not link.exists() and not link.is_symlink():
                    link.symlink_to(os.path.relpath(shell_bin, link_dir))
                    logging.info(f"[fallback-utils] Created {link} -> {os.path.relpath(shell_bin, link_dir)}")
        else:
            logging.warning("[fallback-utils] NO shell found for /bin/sh — init will not run!")

        if (self.initdir / "usr/bin/kmod").exists():
            _enforce_kmod_symlinks(self.initdir)
            self._kmod_installed = True

    def _install_udev(self):
        sysroot = self.config.sysroot
        udev_impl = self.config.udev_impl

        if udev_impl == "mdev":
            self._install_mdev()
            return

        if udev_impl == "eudev":
            udevd_candidates = ["/usr/bin/udevd", "/sbin/udevd", "/usr/sbin/udevd"]
            udevadm_candidates = ["/usr/bin/udevadm", "/sbin/udevadm", "/usr/sbin/udevadm"]
        else:
            udevd_candidates = ["/usr/lib/systemd/systemd-udevd"]
            udevadm_candidates = ["/usr/bin/udevadm"]

        udevd_src = None
        for p in udevd_candidates:
            full = os.path.join(sysroot, p.lstrip("/")) if sysroot else p
            real = os.path.realpath(full)
            if os.path.isfile(full) and not os.path.islink(full):
                udevd_src = full
                break
            elif os.path.islink(full) and os.path.isfile(real) and real != full:
                udevd_src = full
                break
            elif os.path.islink(full):
                logging.warning(f"Skipping broken or circular symlink for udevd: {full} -> {os.readlink(full)}")

        udevadm_src = None
        for p in udevadm_candidates:
            full = os.path.join(sysroot, p.lstrip("/")) if sysroot else p
            real = os.path.realpath(full)
            if os.path.isfile(full) and not os.path.islink(full):
                udevadm_src = full
                break
            elif os.path.islink(full) and os.path.isfile(real) and real != full:
                udevadm_src = full
                break
            elif os.path.islink(full):
                logging.warning(f"Skipping broken or circular symlink for udevadm: {full} -> {os.readlink(full)}")

        if not udevd_src or not udevadm_src:
            logging.warning("udevd or udevadm not found, falling back to mdev")
            self.config.udev_impl = "mdev"
            self._install_mdev()
            return

        _install_binary_with_libs(udevd_src, str(self.initdir), sysroot)
        _install_binary_with_libs(udevadm_src, str(self.initdir), sysroot)

        if sysroot:
            interpreter_path = _get_elf_interpreter(udevadm_src)
            if interpreter_path:
                interpreter_full = os.path.join(sysroot, interpreter_path.lstrip("/"))
                if os.path.exists(interpreter_full):
                    _copy_file_to_initramfs(interpreter_full, str(self.initdir), sysroot)
                    logging.info(f"[udev] Copied dynamic linker: {interpreter_full}")

            lib_paths = _get_elf_dependencies(udevadm_src, sysroot)
            for lib_path in lib_paths:
                if lib_path and os.path.exists(lib_path):
                    _copy_file_to_initramfs(lib_path, str(self.initdir), sysroot)
                    logging.info(f"[udev] Copied library: {lib_path}")

        dest_udevd_usrbin = os.path.join(str(self.initdir), "usr/bin/udevd")
        if not os.path.exists(dest_udevd_usrbin) and not os.path.islink(dest_udevd_usrbin):
            if os.path.exists(udevd_src):
                shutil.copy2(udevd_src, dest_udevd_usrbin)
                os.chmod(dest_udevd_usrbin, 0o755)

        dest_udevadm_usrbin = os.path.join(str(self.initdir), "usr/bin/udevadm")
        if not os.path.exists(dest_udevadm_usrbin) and not os.path.islink(dest_udevadm_usrbin):
            if os.path.exists(udevadm_src):
                shutil.copy2(udevadm_src, dest_udevadm_usrbin)
                os.chmod(dest_udevadm_usrbin, 0o755)

        if udev_impl == "eudev":
            link_dir = self.initdir / "usr/lib/systemd"
            link_dir.mkdir(parents=True, exist_ok=True)
            _make_symlink(link_dir / "systemd-udevd", "../../bin/udevd")

        logging.info("[udev] Copying rules and helpers")
        for d in [
            "/usr/lib/udev/rules.d",
            "/lib/udev/rules.d",
            "/etc/udev/rules.d",
            "/usr/lib/udev",
            "/lib/udev",
        ]:
            self._copy_tree(d)
        for non_initramfs_rule in [
            "70-uaccess.rules",
            "71-seat.rules",
            "73-seat-late.rules",
            "70-power-switch.rules",
        ]:
            for rdir in ["usr/lib/udev/rules.d", "lib/udev/rules.d", "etc/udev/rules.d"]:
                rf = self.initdir / rdir / non_initramfs_rule
                if rf.exists() or rf.is_symlink():
                    try:
                        rf.unlink()
                        logging.debug(f"[udev] Removed desktop rule from initramfs: {non_initramfs_rule}")
                    except Exception:
                        pass
        conf_src = self._resolve_sysroot_path("/etc/udev/udev.conf")
        if os.path.isfile(conf_src):
            _copy_file_to_initramfs(conf_src, str(self.initdir), self.config.sysroot)

        for etc_file in ["/etc/group", "/etc/passwd", "/etc/nsswitch.conf", "/etc/ld.so.conf", "/etc/ld.so.cache"]:
            fpath = self._resolve_sysroot_path(etc_file)
            if os.path.isfile(fpath):
                _copy_file_to_initramfs(fpath, str(self.initdir), self.config.sysroot)

        etc_dir = self.initdir / "etc"
        etc_dir.mkdir(parents=True, exist_ok=True)
        init_group = etc_dir / "group"
        if not init_group.exists() or init_group.stat().st_size == 0:
            init_group.write_text(
                "root:x:0:\n"
                "bin:x:1:\n"
                "daemon:x:2:\n"
                "kmem:x:3:\n"
                "sys:x:4:\n"
                "tty:x:5:\n"
                "disk:x:6:\n"
                "lp:x:7:\n"
                "dialout:x:10:\n"
                "audio:x:11:\n"
                "video:x:12:\n"
                "cdrom:x:15:\n"
                "tape:x:26:\n"
                "kvm:x:36:\n"
                "input:x:104:\n"
                "sgx:x:105:\n"
                "users:x:1000:\n"
            )
            logging.info("[udev] created default /etc/group in initramfs")

        init_passwd = etc_dir / "passwd"
        if not init_passwd.exists() or init_passwd.stat().st_size == 0:
            init_passwd.write_text(
                "root:x:0:0:root:/root:/bin/sh\n"
                "daemon:x:1:1:daemon:/usr/sbin:/bin/false\n"
                "bin:x:2:2:bin:/bin:/bin/false\n"
            )
            logging.info("[udev] created default /etc/passwd in initramfs")

    def _install_mdev(self):
        logging.info("Installing mdev fallback")
        (self.initdir / "etc").mkdir(parents=True, exist_ok=True)
        (self.initdir / "usr/sbin").mkdir(parents=True, exist_ok=True)

        mdev_src = None
        for cand in ["/usr/bin/mdev", "/bin/mdev", "/sbin/mdev"]:
            real = self._resolve_sysroot_path(cand)
            if os.path.exists(real) or os.path.islink(real):
                mdev_src = real
                break
        if mdev_src:
            _install_binary_with_libs(mdev_src, str(self.initdir), self.config.sysroot)
            logging.info(f"[mdev] Installed binary from {mdev_src}")

        mdev_conf = self.initdir / "etc/mdev.conf"
        mdev_conf.write_text("")
        helper = self.initdir / "usr/sbin/mdev-helper"
        helper.write_text(
            "#!/bin/sh\n"
            "[ -b \"/dev/$MDEV\" ] || exit 0\n"
            "uuid=$(blkid -s UUID -o value \"/dev/$MDEV\" 2>/dev/null)\n"
            "label=$(blkid -s LABEL -o value \"/dev/$MDEV\" 2>/dev/null)\n"
            "partuuid=$(blkid -s PARTUUID -o value "
            "\"/dev/$MDEV\" 2>/dev/null)\n"
            "partlabel=$(blkid -s PARTLABEL -o value "
            "\"/dev/$MDEV\" 2>/dev/null)\n"
            "mkdir -p /dev/disk/by-uuid /dev/disk/by-label "
            "/dev/disk/by-partuuid /dev/disk/by-partlabel\n"
            "[ -n \"$uuid\" ]      && ln -sf \"../../$MDEV\" "
            "\"/dev/disk/by-uuid/$uuid\"\n"
            "[ -n \"$label\" ]     && ln -sf \"../../$MDEV\" "
            "\"/dev/disk/by-label/$label\"\n"
            "[ -n \"$partuuid\" ]  && ln -sf \"../../$MDEV\" "
            "\"/dev/disk/by-partuuid/$partuuid\"\n"
            "[ -n \"$partlabel\" ] && ln -sf \"../../$MDEV\" "
            "\"/dev/disk/by-partlabel/$partlabel\"\n"
        )
        helper.chmod(0o755)

    def _resolve_sysroot_path(self, path: str) -> str:
        if self.config.sysroot:
            return os.path.join(self.config.sysroot, path.lstrip("/"))
        return path

    def _copy_tree(self, dir_path: str):
        src_root = self._resolve_sysroot_path(dir_path)
        if not os.path.isdir(src_root):
            return
        for root, dirs, files in os.walk(src_root, followlinks=False):
            for name in files:
                full_src = os.path.join(root, name)
                _copy_file_to_initramfs(
                    full_src, str(self.initdir), self.config.sysroot,
                )
                if os.access(full_src, os.X_OK):
                    try:
                        _install_binary_with_libs(
                            full_src, str(self.initdir),
                            self.config.sysroot,
                        )
                    except Exception:
                        pass

    def _generate_init(self):
        init_path = self.initdir / "init"
        real_init = self.config.init_path
        hu = self.config.host_utils

        shebang   = "#!/bin/sh"
        esc_shell = "/bin/sh"
        sleep_cmd = "sleep 1"
        wait_iter = "30"

        def e(msg: str) -> str:
            return f'echo "{msg}"; echo "{msg}" >/dev/kmsg 2>/dev/null || true'

        def de(msg: str) -> str:
            return f'if [ "$dbg" = "1" ]; then echo "{msg}"; echo "{msg}" >/dev/kmsg 2>/dev/null || true; fi'

        resolve_uuid_lower  = '            _u=$(echo "$_u" | tr "[:upper:]" "[:lower:]")'
        resolve_puuid_lower = '            _pu=$(echo "$_pu" | tr "[:upper:]" "[:lower:]")'

        parse_root   = '    case $_p in root=*)      raw_root=${_p#root=}      ;; esac'
        parse_rootflags = '    case $_p in rootflags=*) raw_rootflags=${_p#rootflags=} ;; esac'
        parse_resume = '    case $_p in resume=*)    raw_resume=${_p#resume=}  ;; esac'
        parse_delay  = '    case $_p in rootdelay=*) rootdelay=${_p#rootdelay=} ;; esac'
        parse_init   = '    case $_p in init=*)      real_init=${_p#init=}     ;; esac'
        check_root   = (
            '[ -z "$raw_root" ] && '
            f'{{ {e("ERROR: root= not found in cmdline")}; '
            f'{e("What to do: add root=/dev/sdX, root=UUID=... or root=LABEL=... to kernel cmdline")}; '
            f'exec {esc_shell}; }}'
        )
        parse_debug  = '    case $_p in debug|rd.debug) dbg=1 ;; esac'

        wait_cond      = f'while [ "$_i" -lt {wait_iter} ]; do'
        wait_found_dev = '    [ -b "$root_dev" ] && break'
        wait_findfs    = (
            '    if command -v findfs >/dev/null 2>&1; then\n'
            '        _f=$(findfs "$raw_root" 2>/dev/null)\n'
            '        [ -b "$_f" ] && root_dev=$_f && break\n'
            '    fi'
        )
        wait_inc       = '    _i=$((_i + 1))'
        if self.config.target_type == 'live':
            check_found = (
                f'if [ -b "$root_dev" ]; then\n'
                f'    {e("rorcut: root hint device: $root_dev")}\n'
                f'else\n'
                f'    {e("rorcut: WARNING: could not resolve root label ($raw_root), will scan all block devices")}\n'
                f'    root_dev=\n'
                f'fi'
            )
        else:
            check_found = (
                f'[ -b "$root_dev" ] || {{\n'
                f'    {e("ERROR: root device not found: $raw_root")}\n'
                f'    {e("What to do: 1) check root= in cmdline, 2) load the storage controller driver: modprobe <module>, 3) run: udevadm trigger")}\n'
                f'    {e("Available block devices:")}\n'
                f'    ls -l /dev/disk/by-uuid/ >/dev/console 2>&1 || true\n'
                f'    dmesg | tail -30 >/dev/console 2>&1 || true\n'
                f'    {e("Dropping to emergency shell. Commands: modprobe <driver>, udevadm trigger, lsblk, mount")}\n'
                f'    exec {esc_shell}\n'
                f'}}'
            )

        resume_cond  = 'if [ -n "$raw_resume" ]; then'
        resume_check = '    [ -b "$_rdev" ] && {'

        disk_mods_str = " ".join(DISK_MODULES)
        sq_candidates_str = " ".join(
            f'"{c}"' for c in SQUASHFS_CANDIDATES
        )

        udev_impl = self.config.udev_impl
        if udev_impl == "eudev":
            udevd_bin = "/usr/bin/udevd"
            udevadm_bin = "/usr/bin/udevadm"
        elif udev_impl == "mdev":
            udevd_bin = ""
            udevadm_bin = ""
        else:
            udevd_bin = "/usr/lib/systemd/systemd-udevd"
            udevadm_bin = "/usr/bin/udevadm"

        lines = [
            shebang,
            "",
            "export PATH='/usr/bin:/usr/sbin:/bin:/sbin'",
            "export LD_LIBRARY_PATH='/usr/lib:/usr/lib64:/lib:/lib64'",
            "export HOME=/",
            "",
            "mount -t proc proc /proc 2>/dev/null || true",
            "mount -t sysfs sysfs /sys 2>/dev/null || true",
            "mount -t devtmpfs devtmpfs /dev 2>/dev/null || mount -t tmpfs tmpfs /dev 2>/dev/null || true",
            "exec >/dev/console 2>&1 </dev/console",
            "",
            "mkdir -p /dev/pts /dev/shm"
            " /dev/disk/by-uuid /dev/disk/by-label"
            " /dev/disk/by-partuuid /dev/disk/by-partlabel",
            "mount -t devpts devpts /dev/pts",
            "mount -t tmpfs  tmpfs  /dev/shm",
            "mount -t tmpfs  -o mode=0755 tmpfs /run 2>/dev/null || true",
            "mkdir -p /run/udev",
            "",
            "resolve_device() {",
            "    local _d=$1",
            "    case $_d in",
            "        UUID=*)",
            "            local _u=${_d#UUID=}",
            resolve_uuid_lower,
            '            echo "/dev/disk/by-uuid/$_u" ;;',
            "        LABEL=*)",
            '            echo "/dev/disk/by-label/${_d#LABEL=}" ;;',
            "        PARTUUID=*)",
            "            local _pu=${_d#PARTUUID=}",
            resolve_puuid_lower,
            '            echo "/dev/disk/by-partuuid/$_pu" ;;',
            "        PARTLABEL=*)",
            '            echo "/dev/disk/by-partlabel/${_d#PARTLABEL=}" ;;',
            '        *) echo "$_d" ;;',
            "    esac",
            "}",
            "",
            "is_squashfs() {",
            "    local _f=$1",
            "    [ -f \"$_f\" ] || return 1",
            "    case \"$_f\" in *.squashfs) return 0 ;; esac",
            "    local _magic",
            "    if command -v od >/dev/null 2>&1 && command -v tr >/dev/null 2>&1; then",
            "        _magic=$(od -A n -N 4 -t x1 \"$_f\" 2>/dev/null | tr -d ' \\n')",
            "        case \"$_magic\" in",
            "            73717368|68737173|73717371|71736873) return 0 ;;",
            "        esac",
            "    fi",
            "    return 1",
            "}",
            "",
            "read -r _cmdline < /proc/cmdline",
            "raw_root=",
            "raw_rootflags=",
            "raw_resume=",
            "rootdelay=0",
            f'real_init="{real_init}"',
            "dbg=0",
            "for _p in $_cmdline; do",
            parse_root,
            parse_rootflags,
            parse_resume,
            parse_delay,
            parse_debug,
            parse_init,
            "done",
            "",
            check_root,
            "",
            de("rorcut: debug mode enabled"),
            de("rorcut: rootdelay=$rootdelay"),
            'if [ "$rootdelay" -gt 0 ] 2>/dev/null; then',
            f'    {de("rorcut: sleeping $rootdelay second(s)...")}',
            "    sleep $rootdelay",
            "fi",
            "",
            de("rorcut: checking modprobe implementation..."),
            "if command -v modprobe >/dev/null 2>&1; then",
            '    _mp=$(command -v modprobe)',
            '    _mp_real=$(readlink -f "$_mp" 2>/dev/null || echo "$_mp")',
            f'    {de("rorcut: modprobe found at $_mp -> $_mp_real")}',
            '    if modprobe --version 2>&1 | grep -qi kmod; then',
            f'        {de("rorcut: using kmod")}',
            "    else",
            f'        {de("rorcut: using toybox modprobe")}',
            "    fi",
            "else",
            f'    {e("rorcut: ERROR: modprobe not found in PATH!")}',
            "fi",
            "",
            "echo [rorcut] loading storage drivers...",
            de("rorcut: loading storage drivers..."),
            f"for _mod in {disk_mods_str}; do",
            '    modprobe -q "$_mod" 2>/dev/null || true',
            "done",
            "",
            de("rorcut: loading sr_mod and cdrom..."),
            "modprobe -q sr_mod 2>/dev/null || true",
            "modprobe -q cdrom 2>/dev/null || true",
            "modprobe -q ide-cd 2>/dev/null || true",
            "",
            de("rorcut: block devices in sysfs:"),
            'if [ "$dbg" = "1" ]; then',
            "    ls -l /sys/block/ 2>&1 | tee /dev/kmsg",
            "fi",
            "",
        ]

        if udev_impl != "mdev":
            lines.extend([
                de("rorcut: starting udevd..."),
                f"if {udevd_bin} --daemon 2>&1; then",
                f'    {de(f"rorcut: udevd started ({udev_impl})")}',
                "else",
                f'    {e("rorcut: WARNING: udevd failed to start!")}',
                "fi",
                "",
                "_udev_pid=0",
                "for _uproc in udevd udevadm; do",
                '    _p=$(cat /proc/*/comm 2>/dev/null | grep -m1 "^${_uproc}$"'
                ' || true)',
                '    if [ -n "$_p" ]; then _udev_pid=1; break; fi',
                "done",
                'if [ "$_udev_pid" = "0" ]; then',
                f'    {e("rorcut: WARNING: no udevd process found!")}',
                "fi",
                "",
                de("rorcut: triggering device detection..."),
                f"{udevadm_bin} trigger --action=add 2>&1 >/dev/kmsg 2>&1",
                "",
                de("rorcut: waiting for devices to settle (timeout 30s)..."),
                f"{udevadm_bin} settle --timeout=30 2>&1 >/dev/kmsg 2>&1",
                "",
            ])
        else:
            lines.extend([
                "echo [rorcut] devtmpfs mode...",
                de("rorcut: devtmpfs mode - settling devices"),
                "",
            ])

        lines.extend([
            "echo [rorcut] looking for root device: $raw_root",
            de('rorcut: looking for root device: $raw_root'),
            "root_dev=$(resolve_device \"$raw_root\")",
            "_i=0",
            wait_cond,
            wait_found_dev,
            wait_findfs,
            "    case \"$raw_root\" in",
            "        LABEL=*)",
            "            _want_label=${raw_root#LABEL=}",
            "            if [ ! -b \"$root_dev\" ]; then",
            "                _dev_found=$(findfs \"LABEL=$_want_label\" 2>/dev/null || true)",
            "                if [ -b \"$_dev_found\" ]; then",
            "                    mkdir -p /dev/disk/by-label",
            "                    ln -sf \"$_dev_found\" \"/dev/disk/by-label/$_want_label\"",
            "                    root_dev=$_dev_found",
            "                else",
            "                    for _dev in /dev/sr* /dev/cdrom /dev/dvd /dev/sd* /dev/vd* /dev/nvme*n*; do",
            "                        [ -b \"$_dev\" ] || continue",
            "                        _iso_label=$(dd if=\"$_dev\" bs=1 skip=32808 count=32 2>/dev/null | tr -d '\\0 ')",
            "                        if [ \"$_iso_label\" = \"$_want_label\" ]; then",
            "                            mkdir -p /dev/disk/by-label",
            "                            ln -sf \"$_dev\" \"/dev/disk/by-label/$_want_label\"",
            "                            root_dev=$_dev; break",
            "                        fi",
            "                    done",
            "                fi",
            "            fi ;;",
            "    esac",
            f"    {sleep_cmd}",
            wait_inc,
            "done",
            "",
        ])

        lines.extend([
            check_found,
            "",
            e("rorcut: root device found: $root_dev"),
            "",
            "raw_resume=",
            "for _p in $_cmdline; do",
            parse_resume,
            "done",
            resume_cond,
            "    _rdev=$(resolve_device \"$raw_resume\")",
            resume_check,
            "        echo 0      > /sys/power/resume_offset 2>/dev/null",
            "        echo $_rdev > /sys/power/resume        2>/dev/null",
            "    }",
            "fi",
            "",
        ])

        if self.config.target_type == "live":
            overlay_upper = self.config.overlay_upper
            overlay_work  = self.config.overlay_work
            use_overlay   = self.config.overlay

            lines.extend([
                "",
                "modprobe -q loop 2>/dev/null || true",
                "modprobe -q dm-mod 2>/dev/null || true",
                "modprobe -q isofs 2>/dev/null || true",
                "modprobe -q squashfs 2>/dev/null || true",
                "modprobe -q vfat 2>/dev/null || true",
                "modprobe -q fat 2>/dev/null || true",
                "modprobe -q exfat 2>/dev/null || true",
                "modprobe -q ntfs3 2>/dev/null || true",
                "modprobe -q ext4 2>/dev/null || true",
                "modprobe -q rfkill 2>/dev/null || true",
            ])
            if use_overlay:
                lines.extend([
                    "modprobe -q overlay  2>/dev/null || true",
                ])
            lines.extend([
                "",
                "mkdir -p /mnt/medium /mnt/squashfs /sysroot",
                "",
                de("rorcut-live: mounting CD-ROM..."),
                "medium_mounted=0",
                "_mt=0",
                "while [ \"$_mt\" -lt 8 ] && [ \"$medium_mounted\" = \"0\" ]; do",
                "    for _dev_pat in"
                ' "$root_dev"'
                " '/dev/mapper/*'"
                " '/dev/sr*' '/dev/cdrom' '/dev/dvd'"
                " '/dev/sd*' '/dev/sd*?'"
                " '/dev/vd*' '/dev/vd*?'"
                " '/dev/nvme*n*' '/dev/nvme*n*p*'; do",
                "        for _dev in $_dev_pat; do",
                '            [ -n "$_dev" ] && [ -b "$_dev" ] || continue',
                "            for _fstype in iso9660 udf; do",
                "                if mount -t \"$_fstype\" -o ro"
                " \"$_dev\" /mnt/medium 2>/dev/null; then",
                "                    if [ -f /mnt/medium/rootfs.squashfs ] || [ -f /mnt/medium/boot/rorkos.uuid ] || is_squashfs /mnt/medium/*.squashfs 2>/dev/null; then",
                f'                        {e("rorcut-live: medium mounted from $_dev (fstype=$_fstype)")}',
                "                        medium_mounted=1",
                "                        break 3",
                "                    fi",
                "                    umount /mnt/medium 2>/dev/null || true",
                "                fi",
                "            done",
                "        done",
                "    done",
                "    if [ \"$medium_mounted\" = \"0\" ]; then",
                "        for _part in /dev/sd*[0-9] /dev/vd*[0-9] /dev/nvme*n*p*; do",
                '            [ -b "$_part" ] || continue',
                "            mkdir -p /mnt/p_scan",
                "            for _pfstype in vfat exfat ntfs3 ext4; do",
                '                if mount -t "$_pfstype" -o ro "$_part" /mnt/p_scan 2>/dev/null; then',
                '                    _isofound=$(find /mnt/p_scan -maxdepth 4 -iname "*dinit*.iso" -o -iname "*rorkos*.iso" -o -iname "*base*.iso" 2>/dev/null | head -n1 || true)',
                '                    if [ -n "$_isofound" ]; then',
                f'                        {e("rorcut-live: found ISO on partition $_part: $_isofound")}',
                '                        for _idx in 0 1 2 3 4 5 6 7; do [ -b "/dev/loop$_idx" ] || mknod "/dev/loop$_idx" b 7 "$_idx" 2>/dev/null || true; done',
                '                        _ldev=$(losetup -f 2>/dev/null || echo /dev/loop7)',
                '                        [ -b "$_ldev" ] || mknod "$_ldev" b 7 7 2>/dev/null || true',
                '                        if losetup -r "$_ldev" "$_isofound" 2>/dev/null; then',
                '                            if mount -t iso9660 -o ro "$_ldev" /mnt/medium 2>/dev/null; then',
                '                                if [ -f /mnt/medium/boot/rorkos.uuid ] || [ -f /mnt/medium/rorkos.uuid ] || [ -f /mnt/medium/rootfs.squashfs ]; then',
                f'                                    {e("rorcut-live: successfully verified and loop-mounted RorkOS ISO from $_part")}',
                "                                    medium_mounted=1",
                "                                    break 2",
                "                                else",
                "                                    umount /mnt/medium 2>/dev/null || true",
                '                                    losetup -d "$_ldev" 2>/dev/null || true',
                "                                fi",
                "                            else",
                '                                losetup -d "$_ldev" 2>/dev/null || true',
                "                            fi",
                "                        fi",
                "                    fi",
                "                    umount /mnt/p_scan 2>/dev/null || true",
                "                fi",
                "            done",
                "        done",
                "    fi",
                "    [ \"$medium_mounted\" = \"1\" ] && break",
                f'    {de("rorcut-live: medium not found yet, retrying... ($_mt/15)")}',
                "    _mt=$((_mt + 1))",
                "    sleep 1",
                "done",
                "if [ \"$medium_mounted\" = \"0\" ]; then",
                f'    {e("rorcut-live: ERROR: could not mount ISO medium after 15 retries!")}',
                f'    {e("rorcut-live: Available block devices:")}',
                f'    {e("rorcut-live: (see dmesg for driver details, try: modprobe ata_piix / ahci / usb_storage)")}',
                "    cat /proc/partitions >/dev/console 2>&1 || true",
                "    dmesg | tail -20 >/dev/console 2>&1 || true",
                f"    exec {esc_shell}",
                "fi",
                "",
                de("rorcut-live: ISO root contents:"),
                'if [ "$dbg" = "1" ]; then',
                "    ls /mnt/medium 2>&1 | while read _l; do",
                f'        {de("rorcut-live:   $_l")}',
                "    done",
                "fi",
                "",
                f'toram={"1" if self.config.toram else "0"}',
                "sqfile=",
                "for _p in $_cmdline; do",
                "    case $_p in",
                "        rorcut.sqfile=*)",
                "            sqfile=${_p#rorcut.sqfile=}",
                f'            {de("rorcut-live: sqfile from cmdline: $sqfile")}',
                "            ;;",
                "        rorcut.toram|toram|copytoram)",
                "            toram=1",
                f'            {de("rorcut-live: toram requested via cmdline")}',
                "            ;;",
                "        rorcut.notoram|notoram)",
                "            toram=0",
                "            ;;",
                "    esac",
                "done",
                "",
                "if [ -n \"$sqfile\" ]; then",
                "    if ! is_squashfs \"/mnt/medium/$sqfile\"; then",
                f'        {e("rorcut-live: WARNING: cmdline sqfile is not squashfs! magic check failed")}',
                f'        {e("rorcut-live: ignoring cmdline sqfile, will auto-detect")}',
                "        sqfile=",
                "    fi",
                "fi",
                "",
                "if [ -z \"$sqfile\" ]; then",
                f"    for _c in {sq_candidates_str}; do",
                "        if is_squashfs \"/mnt/medium/$_c\"; then",
                "            sqfile=$_c",
                f'            {de("rorcut-live: found squashfs (magic ok): $_c")}',
                "            break",
                "        fi",
                "    done",
                "fi",
                "",
                "if [ -z \"$sqfile\" ]; then",
                f'    {de("rorcut-live: scanning ISO (checking magic bytes)...")}',
                "    while IFS= read -r _candidate; do",
                "        case \"$_candidate\" in",
                "            *.iso|*.img)",
                "                case \"$_candidate\" in",
                "                    */grub/*|*/efi/*|*/isolinux/*|*/syslinux/*)",
                "                        continue ;;",
                "                esac ;;",
                "        esac",
                "        if is_squashfs \"$_candidate\"; then",
                "            sqfile=${_candidate#/mnt/medium/}",
                f'            {de("rorcut-live: found via scan (magic ok): $sqfile")}',
                "            break",
                "        fi",
                "    done <<EOF",
                "$(find /mnt/medium -maxdepth 5 -type f 2>/dev/null)",
                "EOF",
                "fi",
                "",
                "if [ -z \"$sqfile\" ]; then",
                f'    {e("rorcut-live: ERROR: no squashfs found on ISO!")}',
                f'    {e("rorcut-live: hint: add rorcut.sqfile=<path> to kernel cmdline")}',
                f'    {e("rorcut-live: hint: or check ISO structure below:")}',
                "    find /mnt/medium -maxdepth 4 -type f 2>/dev/null"
                " | while read _l; do",
                f'        {e("rorcut-live:   $_l")}',
                "    done",
                f"    exec {esc_shell}",
                "fi",
                "",
                "sqpath=\"/mnt/medium/$sqfile\"",
                'if [ "$toram" = "1" ]; then',
                f'    {e("rorcut-live: copying $sqfile to RAM (toram)...")}',
                "    mkdir -p /run/toram",
                "    if mount -t tmpfs -o mode=0755 tmpfs /run/toram 2>/dev/null; then",
                '        if cp "/mnt/medium/$sqfile" /run/toram/rootfs.squashfs; then',
                '            sqpath="/run/toram/rootfs.squashfs"',
                f'            {e("rorcut-live: image copied to RAM successfully")}',
                "            umount /mnt/medium 2>/dev/null || true",
                f'            {e("rorcut-live: boot medium unmounted, safe to remove")}',
                "        else",
                f'            {e("rorcut-live: WARNING: failed to copy squashfs to RAM, using medium directly")}',
                "        fi",
                "    else",
                f'        {e("rorcut-live: WARNING: failed to mount tmpfs for toram, using medium directly")}',
                "    fi",
                "fi",
                "",
                f'{de("rorcut-live: loading loop module...")}',
                "modprobe -q loop 2>/dev/null || true",
                'for _idx in 0 1 2 3 4 5 6 7; do [ -b "/dev/loop$_idx" ] || mknod "/dev/loop$_idx" b 7 "$_idx" 2>/dev/null || true; done',
                f'{de("rorcut-live: mounting $sqpath -> /mnt/squashfs")}',
                'loop_dev=$(losetup -f 2>/dev/null || echo /dev/loop0)',
                '[ -b "$loop_dev" ] || mknod "$loop_dev" b 7 0 2>/dev/null || true',
                'losetup -r "$loop_dev" "$sqpath" 2>/dev/null || true',
                'if ! mount -t squashfs -o ro "$loop_dev" /mnt/squashfs 2>/dev/null; then',
                '    mount -t squashfs -o loop,ro "$sqpath" /mnt/squashfs 2>/dev/null || true',
                'fi',
                'if ! grep -q " /mnt/squashfs squashfs " /proc/mounts; then',
                f'    {e("rorcut-live: ERROR: squashfs mount failed!")}',
                f'    {e("rorcut-live: file details:")}',
                '    ls -lh "$sqpath" 2>&1 | while read _l; do',
                f'        {e("rorcut-live:   $_l")}',
                "    done",
                f'    {e("rorcut-live: first 8 bytes (hex):")}',
                '    od -A n -N 8 -t x1 "$sqpath" 2>&1 | while read _l; do',
                f'        {e("rorcut-live:   $_l")}',
                "    done",
                f"    exec {esc_shell}",
                "fi",
                "",
            ])

            if use_overlay:
                lines.extend([
                    f'{de("rorcut-live: setting up OverlayFS (lower=squashfs ro, upper=tmpfs rw)...")}',
                    f"mkdir -p {overlay_upper} {overlay_work}",
                    "",
                    f'{de("rorcut-live: mounting tmpfs on overlay upper/work...")}',
                    f"if ! mount -t tmpfs -o mode=0755 tmpfs"
                    f" $(dirname {overlay_upper}); then",
                    f'    {e("rorcut-live: ERROR: tmpfs mount for overlay failed!")}',
                    f"    exec {esc_shell}",
                    "fi",
                    f"mkdir -p {overlay_upper} {overlay_work}",
                    "",
                    f'{e("rorcut-live: mounting overlay -> /sysroot...")}',
                    "if ! mount -t overlay overlay"
                    f" -o lowerdir=/mnt/squashfs"
                    f",upperdir={overlay_upper}"
                    f",workdir={overlay_work}"
                    " /sysroot; then",
                    f'    {e("rorcut-live: ERROR: overlay mount failed!")}',
                    f'    {e("rorcut-live: trying ro squashfs fallback...")}',
                    "    if ! mount -t squashfs -o ro"
                    " /mnt/squashfs /sysroot 2>/dev/null; then",
                    f'        {e("rorcut-live: ERROR: fallback also failed!")}',
                    f"        exec {esc_shell}",
                    "    fi",
                    f'    {e("rorcut-live: WARNING: running read-only (no overlay)")}',
                    "fi",
                    "",
                    f'{e("rorcut-live: root filesystem ready (overlayfs rw)")}',
                    f'{de("rorcut-live: /sysroot contents:")}',
                    'if [ "$dbg" = "1" ]; then',
                    "    ls /sysroot 2>&1 | while read _l; do",
                    f'        {de("rorcut-live:   $_l")}',
                    "    done",
                    "fi",
                    "",
                ])
            else:
                lines.extend([
                    f'{e("rorcut-live: mounting squashfs directly as root (read-only)...")}',
                    "if ! mount -t squashfs -o ro"
                    " /mnt/squashfs /sysroot; then",
                    f'    {e("rorcut-live: ERROR: direct squashfs mount failed!")}',
                    f"    exec {esc_shell}",
                    "fi",
                    "",
                    f'{e("rorcut-live: root filesystem mounted (read-only)")}',
                    f'{de("rorcut-live: /sysroot contents:")}',
                    'if [ "$dbg" = "1" ]; then',
                    "    ls /sysroot 2>&1 | while read _l; do",
                    f'        {de("rorcut-live:   $_l")}',
                    "    done",
                    "fi",
                    "",
                ])
        else:
            ro = "ro" if self.config.ro_mnt else "rw"
            lines.extend([
                f'_mopt="{ro}"',
                '[ -n "$raw_rootflags" ] && _mopt="$_mopt,$raw_rootflags"',
                e("rorcut: mounting $root_dev with options: $_mopt..."),
                'mount -o "$_mopt" "$root_dev" /sysroot 2>&1 || {',
                f'    {e("rorcut: ERROR: failed to mount root!")}',
                f'    {e("rorcut: What to do: 1) check root= in cmdline, 2) load the filesystem/controller driver: modprobe <module>, 3) see dmesg below")}',
                f'    {e("rorcut: dmesg output:")}',
                "    dmesg | tail -20 >/dev/console 2>&1 || true",
                f'    exec {esc_shell}',
                "}",
            ])

        INIT_FALLBACKS = [
            "/sbin/init", "/usr/sbin/init",
            "/usr/bin/dinit", "/sbin/openrc-init", "/usr/sbin/openrc-init",
            "/usr/bin/init", "/bin/init",
        ]
        fallbacks_str = " ".join(INIT_FALLBACKS)

        lines.extend([
            "",
            de('rorcut: checking "$real_init" in new root...'),
            f'_init_bin=""',
            f'for _cand in "$real_init" {fallbacks_str}; do',
            f'    if [ -n "$_cand" ] && {{ [ -e "/sysroot$_cand" ] || [ -L "/sysroot$_cand" ]; }}; then',
            f'        _cur="$_cand"',
            f'        while [ -L "/sysroot$_cur" ]; do',
            f'            _target=$(readlink "/sysroot$_cur" 2>/dev/null || true)',
            f'            [ -z "$_target" ] && break',
            f'            case "$_target" in',
            f'                /*) _cur="$_target" ;;',
            f'                *)  _dir=$(dirname "$_cur"); _cur="${{_dir%/}}/$_target" ;;',
            f'            esac',
            f'        done',
            f'        if [ -x "/sysroot$_cur" ] && [ ! -d "/sysroot$_cur" ]; then',
            f'            _init_bin="$_cur"',
            f'            {de("rorcut: found init: $_init_bin")}',
            f'            break',
            f'        fi',
            f'    fi',
            f'done',
            f'if [ -z "$_init_bin" ]; then',
            f'    {e("rorcut: ERROR: no init found in new root!")}',
            f'    {e("What to do: 1) check that the root filesystem is built correctly, 2) /sbin/init exists and is executable, 3) its dynamic libraries are present (ldd)")}',
            f'    {e("rorcut: contents of /sysroot:")}',
            "    ls /sysroot >/dev/console 2>&1 || true",
            f'    {e("rorcut: cannot start init, dropping to emergency shell")}',
            f"    exec {esc_shell}",
            f'fi',
            "",
            de("rorcut: moving virtual filesystems into /sysroot..."),
            "mkdir -p /sysroot/dev /sysroot/proc /sysroot/sys /sysroot/run /sysroot/sys/fs/cgroup /sysroot/mnt /sysroot/overlay 2>/dev/null || true",
            "mount -t devtmpfs devtmpfs /sysroot/dev 2>/dev/null || mount -o rbind /dev /sysroot/dev 2>/dev/null || true",
            "mount -t proc proc /sysroot/proc 2>/dev/null || mount --bind /proc /sysroot/proc 2>/dev/null || true",
            "mount -t sysfs sysfs /sysroot/sys 2>/dev/null || mount --bind /sys /sysroot/sys 2>/dev/null || true",
            "mount -t cgroup2 cgroup2 /sysroot/sys/fs/cgroup 2>/dev/null || true",
            "mkdir -p /sysroot/dev/pts /sysroot/dev/shm 2>/dev/null || true",
            "mount -t devpts devpts /sysroot/dev/pts 2>/dev/null || true",
            "mount -t tmpfs -o mode=1777,nodev,nosuid shm /sysroot/dev/shm 2>/dev/null || true",
            "[ -c /sysroot/dev/tty0 ] || mknod /sysroot/dev/tty0 c 4 0 2>/dev/null || true",
            "[ -c /sysroot/dev/tty1 ] || mknod /sysroot/dev/tty1 c 4 1 2>/dev/null || true",
            "[ -c /sysroot/dev/console ] || mknod /sysroot/dev/console c 5 1 2>/dev/null || true",
            "[ -c /sysroot/dev/null ] || mknod /sysroot/dev/null c 1 3 2>/dev/null || true",
            "[ -c /sysroot/dev/zero ] || mknod /sysroot/dev/zero c 1 5 2>/dev/null || true",
            "[ -c /sysroot/dev/rfkill ] || mknod -m 0660 /sysroot/dev/rfkill c 10 242 2>/dev/null || true",
            de("rorcut: mounting tmpfs on /sysroot/run..."),
            "mount -t tmpfs tmpfs /sysroot/run 2>/dev/null || true",
            "chmod 755 /sysroot/run 2>/dev/null || true",
            "mkdir -p /sysroot/mnt/squashfs /sysroot/mnt/medium /sysroot/overlay /sysroot/run/udev /sysroot/run/dinit.d /sysroot/run/dbus /sysroot/run/sddm /sysroot/var/lib/sddm /sysroot/var/run/sddm /sysroot/var/lib/dbus /sysroot/etc/dinit /sysroot/run/user/0 /sysroot/run/user/1000 /sysroot/var/log /sysroot/var/lib/dbus /sysroot/etc/sway/config.d /sysroot/run/systemd /sysroot/run/service /sysroot/tmp /sysroot/var/tmp 2>/dev/null || true",
            "chmod 755 /sysroot/run/udev /sysroot/var/log 2>/dev/null || true",
            "chmod 700 /sysroot/run/user/0 2>/dev/null || true",
            "busybox chmod 700 /sysroot/run/user/1000 2>/dev/null || chmod 700 /sysroot/run/user/1000 2>/dev/null || true",
            "busybox chown 1000:999 /sysroot/run/user/1000 2>/dev/null || chown 1000:999 /sysroot/run/user/1000 2>/dev/null || true",
            "busybox chmod 755 /sysroot/run/sddm /sysroot/var/lib/sddm 2>/dev/null || chmod 755 /sysroot/run/sddm /sysroot/var/lib/sddm 2>/dev/null || true",
            "busybox chown 64:64 /sysroot/run/sddm /sysroot/var/lib/sddm 2>/dev/null || chown 64:64 /sysroot/run/sddm /sysroot/var/lib/sddm 2>/dev/null || true",
            "busybox chmod 1777 /sysroot/tmp /sysroot/var/tmp 2>/dev/null || chmod 1777 /sysroot/tmp /sysroot/var/tmp 2>/dev/null || true",
            "touch /sysroot/var/log/wtmp /sysroot/run/utmp /sysroot/run/utmpx /sysroot/var/log/lastlog 2>/dev/null || true",
            "chmod 0666 /sysroot/run/utmp /sysroot/run/utmpx /sysroot/var/log/wtmp /sysroot/var/log/lastlog 2>/dev/null || true",
            "chmod 755 /sysroot/run/dbus 2>/dev/null || true",
            "rm -rf /sysroot/var/run 2>/dev/null || true",
            "ln -s /run /sysroot/var/run 2>/dev/null || true",
            "mkdir -p /sysroot/var/db/dhcpcd /sysroot/run/dhcpcd /sysroot/home/rorkos 2>/dev/null || true",
            "busybox chown -R 1000:999 /sysroot/home/rorkos 2>/dev/null || chown -R 1000:999 /sysroot/home/rorkos 2>/dev/null || true",
            "busybox chown 52:52 /sysroot/var/db/dhcpcd /sysroot/run/dhcpcd 2>/dev/null || chown 52:52 /sysroot/var/db/dhcpcd /sysroot/run/dhcpcd 2>/dev/null || true",
            "busybox chmod 4755 /sysroot/usr/bin/doas 2>/dev/null || chmod 4755 /sysroot/usr/bin/doas 2>/dev/null || true",
            "busybox chmod 1777 /sysroot/run/sddm /sysroot/var/lib/sddm 2>/dev/null || chmod 1777 /sysroot/run/sddm /sysroot/var/lib/sddm 2>/dev/null || true",
            "udevadm control --exit 2>/dev/null || true",
            "for _p in $(pidof udevd 2>/dev/null); do kill -9 $_p 2>/dev/null || true; done",
            f'if [ "$toram" = "1" ]; then',
            '    umount -f /mnt/medium 2>/dev/null || true',
            'fi',
            e(f"rorcut: exec switch_root /sysroot $_init_bin"),
            e("rorcut: handing over to system init..."),
            f'if command -v busybox >/dev/null 2>&1 && busybox --list 2>/dev/null | grep -q "^switch_root$"; then',
            f'    exec busybox switch_root /sysroot $_init_bin',
            f'else',
            f'    exec switch_root /sysroot $_init_bin',
            f'fi',
            "",
            e("rorcut: FATAL: switch_root failed!"),
            f"exec {esc_shell}",
        ])

        with open(init_path, "w") as f:
            f.write("\n".join(lines) + "\n")
        os.chmod(init_path, 0o755)

    def install_files(self):
        etc_dir = self.initdir / "etc"
        etc_dir.mkdir(parents=True, exist_ok=True)
        (etc_dir / "ld-musl-x86_64.path").write_text("/usr/lib\n/usr/lib64\n/lib\n/lib64\n")
        usr_lib = self.initdir / "usr/lib"
        usr_lib.mkdir(parents=True, exist_ok=True)
        ld_musl = usr_lib / "ld-musl-x86_64.so.1"
        if ld_musl.exists() or ld_musl.is_symlink():
            ld_musl.unlink()
        ld_musl.symlink_to("libc.so")
        lib_dir = self.initdir / "lib"
        if not lib_dir.exists() and not lib_dir.is_symlink():
            lib_dir.symlink_to("usr/lib")
        ld_musl_lib = self.initdir / "lib/ld-musl-x86_64.so.1"
        if not ld_musl_lib.exists() and not ld_musl_lib.is_symlink():
            try:
                ld_musl_lib.symlink_to("libc.so")
            except Exception:
                pass

        for item in (self.config.install_items or []):
            real = self._resolve_sysroot_path(item)
            if os.path.exists(real) or os.path.islink(real):
                _install_binary_with_libs(
                    real, str(self.initdir), self.config.sysroot,
                )
            else:
                logging.warning(f"install item not found: {item}")

    def _generate_mod_deps(self, kernel_dir: str) -> str:
        dep_file = os.path.join(kernel_dir, "modules.dep")
        kernel_ver = os.path.basename(kernel_dir.rstrip("/"))
        sysroot = self.config.sysroot or "/"

        depmod = shutil.which("depmod")
        if depmod:
            logging.info(f"running depmod -b {sysroot} {kernel_ver}")
            try:
                r = subprocess.run(
                    [depmod, "-b", sysroot, "-a", kernel_ver],
                    capture_output=True, text=True, timeout=60,
                )
                if r.returncode == 0 and os.path.exists(dep_file):
                    logging.info("depmod succeeded")
                    return dep_file
                logging.warning(f"depmod failed (rc={r.returncode}): {r.stderr.strip()}")
            except Exception as exc:
                logging.warning(f"depmod error: {exc}")

        logging.warning("depmod unavailable or failed, scanning kernel dir (no dep info)")
        kernel_subdir = os.path.join(kernel_dir, "kernel")
        if not os.path.isdir(kernel_subdir):
            logging.warning(f"no kernel/ subdir in {kernel_dir}")
            return ""

        lines = []
        for root, _, files in os.walk(kernel_subdir):
            for fname in files:
                if not any(fname.endswith(ext) for ext in (".ko", ".ko.xz", ".ko.gz", ".ko.zst")):
                    continue
                rel = os.path.relpath(os.path.join(root, fname), kernel_dir)
                lines.append(f"{rel}:\n")

        if not lines:
            return ""

        import tempfile
        tmp = tempfile.NamedTemporaryFile(
            mode="w", suffix="modules.dep", delete=False
        )
        tmp.writelines(lines)
        tmp.close()
        logging.warning(f"scan fallback: {len(lines)} modules, NO dependency info")
        return tmp.name

    def _load_mod_deps(
        self, kernel_dir: str
    ) -> Dict[str, Tuple[str, List[str]]]:
        mod_deps: Dict[str, Tuple[str, List[str]]] = {}
        dep_file = self._generate_mod_deps(kernel_dir)
        if not dep_file or not os.path.exists(dep_file):
            return mod_deps
        with open(dep_file) as f:
            for line in f:
                line = line.strip()
                if ":" not in line:
                    continue
                mod_path, deps_str = line.split(":", 1)
                mod_path = mod_path.strip()
                mod_name = _strip_ko_ext(os.path.basename(mod_path))
                deps = [
                    _strip_ko_ext(os.path.basename(d.strip()))
                    for d in deps_str.strip().split()
                    if d.strip()
                ]
                mod_deps[mod_name] = (mod_path, deps)
        return mod_deps

    def _resolve_module_with_deps(
        self,
        name: str,
        mod_deps: Dict[str, Tuple[str, List[str]]],
        needed: Set[str],
    ):
        if name in needed:
            return
        name_norm = name.replace("-", "_")
        name_dash = name.replace("_", "-")
        actual_name = None
        for n in (name, name_norm, name_dash):
            if n in mod_deps:
                actual_name = n
                break
        if actual_name is None:
            logging.debug(f"  module not in modules.dep: {name}")
            return
        needed.add(actual_name)
        _, deps = mod_deps[actual_name]
        for dep in deps:
            self._resolve_module_with_deps(dep, mod_deps, needed)

    def _copy_module(
        self,
        mod_name: str,
        mod_deps: Dict[str, Tuple[str, List[str]]],
        kernel_dir: str,
        dest_mod_dir: str,
    ) -> bool:
        if mod_name not in mod_deps:
            return False
        rel_path = mod_deps[mod_name][0]
        src = os.path.join(kernel_dir, rel_path)
        if not os.path.exists(src):
            return False
        
        dst = os.path.join(dest_mod_dir, rel_path)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        logging.debug(f"  module: {rel_path}")
        return True


    def _pick_kernel_modules_dir(self) -> Tuple[str, str]:
        if self.config.drivers_dir:
            kdir = self.config.drivers_dir
            if self.config.sysroot:
                kdir = os.path.join(self.config.sysroot, kdir.lstrip("/"))
            return kdir, os.path.basename(kdir.rstrip("/"))

        modules_root = os.path.join(
            self.config.sysroot, "lib/modules"
        ) if self.config.sysroot else "/lib/modules"

        if os.path.isdir(modules_root):
            entries = sorted(
                (e for e in os.listdir(modules_root)
                 if os.path.isdir(os.path.join(modules_root, e))),
                key=_kernel_version_key,
            )
        else:
            entries = []

        if not entries:
            kver = self.config.kernel
            return os.path.join(modules_root, kver), kver

        if len(entries) == 1:
            kver = entries[0]
            logging.info(f"kernel modules: using {kver}")
            return os.path.join(modules_root, kver), kver

        if self.config.kernel in entries:
            kver = self.config.kernel
            logging.info(f"kernel modules: using {kver}")
            return os.path.join(modules_root, kver), kver

        kver = entries[-1]
        logging.info(f"kernel modules: defaulting to latest {kver}")
        return os.path.join(modules_root, kver), kver

    def _install_kernel_modules(self):
        kernel_dir, kernel_ver = self._pick_kernel_modules_dir()
        if not os.path.isdir(kernel_dir):
            logging.warning(f"kernel module dir not found: {kernel_dir}")
            return
        dest_mod_dir = os.path.join(
            str(self.initdir), f"lib/modules/{kernel_ver}"
        )
        os.makedirs(dest_mod_dir, exist_ok=True)
        for meta in [
            "modules.dep", "modules.alias", "modules.symbols",
            "modules.builtin", "modules.order", "modules.builtin.bin",
            "modules.alias.bin", "modules.dep.bin", "modules.symbols.bin",
            "modules.softdep", "modules.devname",
        ]:
            src = os.path.join(kernel_dir, meta)
            if os.path.exists(src):
                shutil.copy2(src, os.path.join(dest_mod_dir, meta))
        mod_deps = self._load_mod_deps(kernel_dir)
        if not mod_deps:
            return
        needed: Set[str] = set()

        for m in (self.config.drivers
                  + self.config.add_drivers
                  + self.config.force_drivers):
            self._resolve_module_with_deps(m, mod_deps, needed)

        for m in DISK_MODULES:
            self._resolve_module_with_deps(m, mod_deps, needed)

        fs_modules: Dict[str, List[str]] = {
            "ext4":     ["ext4", "mbcache", "jbd2", "crc16"],
            "ext3":     ["ext4", "mbcache", "jbd2", "crc16"],
            "ext2":     ["ext2", "mbcache"],
            "vfat":     ["vfat", "fat", "nls_cp437", "nls_ascii"],
            "fat":      ["vfat", "fat", "nls_cp437", "nls_ascii"],
            "btrfs":    ["btrfs", "raid6_pq", "xor"],
            "xfs":      ["xfs"],
            "ntfs":     ["ntfs3"],
            "ntfs3":    ["ntfs3"],
            "squashfs": ["squashfs"],
            "overlay":  ["overlay"],
            "f2fs":     ["f2fs"],
            "reiserfs": ["reiserfs"],
            "jfs":      ["jfs"],
        }
        for fs in self.config.filesystems:
            for mod in fs_modules.get(fs, []):
                self._resolve_module_with_deps(mod, mod_deps, needed)

        if self.config.target_type == "live":
            for m in ["isofs", "squashfs", "overlay"]:
                self._resolve_module_with_deps(m, mod_deps, needed)

        if self.config.hostonly:
            try:
                with open("/proc/modules") as f:
                    for line in f:
                        mod_name = line.split()[0]
                        self._resolve_module_with_deps(
                            mod_name, mod_deps, needed
                        )
                logging.info(
                    f"[hostonly] {len(needed)} modules from /proc/modules"
                )
            except Exception as e:
                logging.warning(f"Cannot read /proc/modules: {e}")

        if not needed:
            logging.info("Copying ALL kernel modules")
            copied = sum(
                1 for m in mod_deps
                if self._copy_module(
                    m, mod_deps, kernel_dir, dest_mod_dir
                )
            )
            logging.info(f"Copied {copied} modules")
            return

        copied = 0
        for mod_name in needed:
            if self._copy_module(
                mod_name, mod_deps, kernel_dir, dest_mod_dir
            ):
                copied += 1
        logging.info(
            f"Kernel modules: {copied} copied of {len(needed)} needed"
        )

        for root, _, files in os.walk(dest_mod_dir):
            for fn in files:
                if fn.endswith(".ko.xz"):
                    xz_path = os.path.join(root, fn)
                    ko_path = xz_path[:-3]
                    try:
                        import lzma
                        with lzma.open(xz_path, "rb") as f_in, open(ko_path, "wb") as f_out:
                            shutil.copyfileobj(f_in, f_out)
                        os.unlink(xz_path)
                    except Exception as e:
                        logging.warning(f"Failed to decompress {fn}: {e}")


        depmod = shutil.which("depmod")
        if depmod:
            try:
                subprocess.run(
                    [depmod, "-b", str(self.initdir), "-a", kernel_ver],
                    capture_output=True, text=True, timeout=60,
                )
                logging.info("depmod on initramfs succeeded")
            except Exception as exc:
                logging.warning(f"depmod on initramfs failed: {exc}")

    def _create_early_microcode(self):
        early_d = self.early_cpio_dir / "d"
        early_d.mkdir(parents=True, exist_ok=True)
        if not self.config.early_microcode:
            return

        cpu_vendor = ""
        if self.config.hostonly:
            try:
                with open("/proc/cpuinfo") as f:
                    for line in f:
                        if "vendor_id" in line:
                            cpu_vendor = line.split(":")[1].strip().lower()
                            break
            except Exception:
                pass

        fw_dirs = []
        if self.config.sysroot:
            fw_dirs.extend([
                Path(self.config.sysroot) / "lib/firmware",
                Path(self.config.sysroot) / "usr/lib/firmware",
            ])
        fw_dirs.extend([
            Path("/lib/firmware"),
            Path("/usr/lib/firmware"),
        ])

        if not self.config.hostonly or "intel" in cpu_vendor:
            intel_dest = early_d / "kernel/x86/microcode/GenuineIntel.bin"
            for fw in fw_dirs:
                intel_path = fw / "intel-ucode"
                if intel_path.is_dir():
                    intel_files = sorted(f for f in intel_path.glob("*") if f.is_file())
                    if intel_files:
                        intel_dest.parent.mkdir(parents=True, exist_ok=True)
                        with open(intel_dest, "wb") as out_f:
                            for uf in intel_files:
                                with open(uf, "rb") as inp:
                                    shutil.copyfileobj(inp, out_f)
                        logging.info(f"Intel microcode added from {intel_path}")
                        break

        if not self.config.hostonly or "amd" in cpu_vendor:
            amd_dest = early_d / "kernel/x86/microcode/AuthenticAMD.bin"
            for fw in fw_dirs:
                amd_path = fw / "amd-ucode"
                if amd_path.is_dir():
                    amd_files = sorted(f for f in amd_path.glob("microcode_amd*.bin") if f.is_file())
                    if not amd_files:
                        amd_files = sorted(f for f in amd_path.glob("*") if f.is_file())
                    if amd_files:
                        amd_dest.parent.mkdir(parents=True, exist_ok=True)
                        with open(amd_dest, "wb") as out_f:
                            for uf in amd_files:
                                with open(uf, "rb") as inp:
                                    shutil.copyfileobj(inp, out_f)
                        logging.info(f"AMD microcode added from {amd_path}")
                        break

    def _pack_cpio(self, directory: Path, output: Path,
                   reproducible: bool) -> None:
        filelist = []
        for root, dirs, files in os.walk(directory):
            for name in dirs + files:
                rel = os.path.relpath(
                    os.path.join(root, name), directory
                )
                if not rel.startswith("./"):
                    rel = "./" + rel
                filelist.append(rel + "\n")
        if reproducible:
            filelist.sort()
        payload = "".join(filelist).encode()

        if self.config.cpio == "cpio":
            with open(output, "wb") as out_f:
                proc = subprocess.Popen(
                    ["cpio", "-o", "-H", "newc"],
                    stdin=subprocess.PIPE,
                    stdout=out_f,
                    cwd=str(directory),
                )
                proc.communicate(payload)
                if proc.returncode != 0:
                    raise subprocess.CalledProcessError(
                        proc.returncode, ["cpio"]
                    )
            return

        rcpio_bin = _find_rcpio()
        if not rcpio_bin:
            logging.error(
                "Sorry, rcpio was not found on your system. Please use the --cpio=cpio flag to switch to the system cpio."
            )
            sys.exit(1)

        cmd = [rcpio_bin, "cpio"]
        if reproducible:
            cmd.append("--reproducible")
        cmd.append(str(output))
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            cwd=str(directory),
        )
        proc.communicate(payload)
        if proc.returncode != 0:
            raise subprocess.CalledProcessError(
                proc.returncode, [rcpio_bin, "cpio"]
            )

    def _compress(self, input_path: Path, output_path: Path) -> None:
        comp = self.config.compress
        if not comp or comp == "none":
            shutil.copy2(input_path, output_path)
            return
        comp_cmd = COMPRESSORS.get(comp, [comp])
        if not shutil.which(comp_cmd[0]):
            if comp == "gzip":
                comp_cmd = ["gzip", "-9", "-n"]
            else:
                logging.warning(
                    f"{comp_cmd[0]} not found, storing uncompressed"
                )
                shutil.copy2(input_path, output_path)
                return
        with open(input_path, "rb") as inp, \
                open(output_path, "wb") as out:
            subprocess.run(comp_cmd, stdin=inp, stdout=out, check=True)

    def pack_cpio(self) -> Path:
        lib64_dir = self.initdir / "usr/lib64"
        lib_dir = self.initdir / "usr/lib"
        if lib64_dir.exists():
            lib_dir.mkdir(parents=True, exist_ok=True)
            for item in lib64_dir.iterdir():
                dest = lib_dir / item.name
                if not dest.exists():
                    if item.is_symlink():
                        target = os.readlink(item)
                        dest.symlink_to(target)
                    elif item.is_file():
                        shutil.copy2(item, dest)

        main_img = self.tmpdir / "initramfs.img"
        self._pack_cpio(self.initdir, main_img, self.config.reproducible)

        if self.config.compress and self.config.compress != "none":
            ext_map = {
                "gzip": ".gz", "lz4": ".lz4",
                "zstd": ".zst", "xz": ".xz",
            }
            ext = ext_map.get(self.config.compress, ".compressed")
            compressed_main = self.tmpdir / f"initramfs.img{ext}"
            self._compress(main_img, compressed_main)
            main_part = compressed_main
        else:
            main_part = main_img

        early_has = (
            any((self.early_cpio_dir / "d").rglob("*"))
            if self.config.early_microcode else False
        )
        if early_has:
            early_img = self.tmpdir / "early.cpio"
            self._pack_cpio(
                self.early_cpio_dir / "d",
                early_img,
                self.config.reproducible,
            )
            combined = self.tmpdir / "combined.img"
            with open(combined, "wb") as dst:
                with open(early_img, "rb") as src_early:
                    shutil.copyfileobj(src_early, dst)
                early_len = dst.tell()
                pad_len = (512 - (early_len % 512)) % 512
                if pad_len > 0:
                    dst.write(b"\x00" * pad_len)
                with open(main_part, "rb") as src_main:
                    shutil.copyfileobj(src_main, dst)
            return combined

        return main_part

    def finalize(self):
        out_path = Path(self.outfile_final)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if out_path.exists() and not self.config.force:
            raise FileExistsError(
                f"{self.outfile_final} exists, use --force to overwrite"
            )
        final_img = self.pack_cpio()
        shutil.copy2(final_img, self.outfile_final)
        logging.info(f"Created: {self.outfile_final}")

    def cleanup(self):
        if not self.config.keep:
            shutil.rmtree(self.tmpdir, ignore_errors=True)

    def run(self):
        logging.info(f"rorcut v{VERSION} - building initramfs")
        logging.info(f"  kernel     : {self.config.kernel}")
        logging.info(f"  output     : {self.outfile_final}")
        logging.info(f"  tmpdir     : {self.tmpdir}")
        logging.info(f"  host-utils : {self.config.host_utils}")
        logging.info(f"  kmod       : {self.config.use_kmod}")
        logging.info(f"  hostonly   : {self.config.hostonly}")
        logging.info(f"  target     : {self.config.target_type}")
        logging.info(f"  udev       : {self.config.udev_impl}")
        if self.config.cpio == "cpio":
            logging.info("  engine     : system cpio (--cpio=cpio)")
        else:
            rcpio_bin = _find_rcpio()
            if not rcpio_bin:
                logging.error(
                    "Sorry, rcpio was not found on your system. Please use the --cpio=cpio flag to switch to the system cpio."
                )
                sys.exit(1)
            logging.info(f"  engine     : rcpio ({rcpio_bin})")
        logging.info(f"  overlay    : {self.config.overlay}"
                     + (f" (upper={self.config.overlay_upper},"
                        f" work={self.config.overlay_work})"
                        if self.config.overlay else ""))

        self.setup_directories()

        if self.config.host_utils:
            self._install_host_utils()
        else:
            if self.config.use_kmod:
                self._install_kmod()
            self._install_base_utils()
            if self._kmod_installed or (self.initdir / "usr/bin/kmod").exists():
                _enforce_kmod_symlinks(self.initdir)

        self._install_udev()
        self._generate_init()
        self.install_files()

        if not self.config.no_kernel:
            self._install_kernel_modules()

        self._create_early_microcode()

        if not self.config.dry_run:
            self.finalize()
        else:
            logging.info(f"Dry run - tmpdir kept: {self.tmpdir}")
            self.config.keep = True
        self.cleanup()

def cmd_list_content(config: Config):
    image_path = config.list_content or config.outfile
    if not image_path or not os.path.exists(image_path):
        logging.error(f"Image not found: {image_path}")
        sys.exit(1)
    rcpio_bin = _find_rcpio()
    target_img = image_path
    cleanup_tmp = None
    if rcpio_bin:
        try:
            with open(image_path, "rb") as f:
                head = f.read(6)
            if head in (b"070701", b"070702"):
                p_skip = subprocess.run(
                    [rcpio_bin, "skipcpio", image_path],
                    capture_output=True,
                )
                if p_skip.returncode == 0 and len(p_skip.stdout) > 6:
                    tfile = tempfile.NamedTemporaryFile(delete=False)
                    tfile.write(p_skip.stdout)
                    tfile.close()
                    target_img = tfile.name
                    cleanup_tmp = tfile.name
        except Exception:
            pass
    try:
        with open(target_img, "rb") as f:
            magic = f.read(6)
        if magic[:2] == b"\x1f\x8b":
            dec = ["zcat"]
        elif magic[:3] == b"BZh":
            dec = ["bzcat"]
        elif magic[:4] == b"\xfd7zX":
            dec = ["xzcat"]
        elif magic[:4] == b"\x28\xb5\x2f\xfd":
            dec = ["zstdcat"]
        else:
            dec = ["cat"]
        p1 = subprocess.Popen(dec + [target_img], stdout=subprocess.PIPE)
        p2 = subprocess.Popen(
            ["cpio", "-it"],
            stdin=p1.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        stdout, _ = p2.communicate()
        print(stdout.decode(errors="replace"))
    except Exception as e:
        logging.error(f"Error: {e}")
    finally:
        if cleanup_tmp and os.path.exists(cleanup_tmp):
            try:
                os.unlink(cleanup_tmp)
            except OSError:
                pass

def main():
    logging.basicConfig(
        level=logging.WARNING,
        format="rorcut: %(levelname)s: %(message)s",
    )
    config = Config()
    config.parse_args()

    if config.list_content is not None:
        cmd_list_content(config)
        return

    if config.regenerate_all:
        found = list(Path("/boot").glob("initramfs-*.img"))
        if not found:
            logging.warning("no initramfs images found in /boot")
            return
        for img in found:
            m = re.search(r"initramfs-(.+)\.img", img.name)
            if not m:
                continue
            sub = Config()
            sub.__dict__.update(config.__dict__)
            sub.kernel = m.group(1)
            sub.outfile = str(img)
            sub.force = True
            ImageBuilder(sub).run()
        return

    ImageBuilder(config).run()

if __name__ == "__main__":
    main()
