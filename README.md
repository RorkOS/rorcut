# rorcut

Initramfs generator and cpio packaging utility for RorkOS.

## Description

rorcut generates lightweight, modular initramfs images supporting live overlayfs boot, udev/mdev, host utility injection, and kernel module resolution. Includes rcpio, a fast Rust-based cpio archive generator.

## Components

- `rorcut.py`: Main initramfs generation tool.
- `src/`: Rust implementation of rcpio and skipcpio.

## Dependencies

- python3
- kmod (depmod, modinfo)
- rust / cargo (to build rcpio)

## Building rcpio

```sh
cargo build --release
cp target/release/rcpio .
```

## Usage

```sh
python3 rorcut.py [options] <kernel-version>
```

### Common Options

- `-f, --force <output>`: Destination initramfs image path.
- `-r, --sysroot <path>`: Source sysroot/rootfs directory.
- `--target {local,live}`: Target image mode (default: local).
- `--udev {eudev,mdev,none}`: Device manager to embed.
- `--host-utils`: Include essential rescue shell utilities.
- `--add-drivers <list>`: Additional kernel modules to pack.
- `--overlay`: Enable overlayfs support.
- `-v, --verbose`: Verbose logging.

### Example

Generate live initramfs:
```sh
python3 rorcut.py --target live --host-utils --udev eudev -r /path/to/rootfs -v -f ./initramfs.img 7.2.6-rorkos-xanmod-xanmod1
```
