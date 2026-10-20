use std::collections::HashSet;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use anyhow::{Context, Result};
use crate::copy::install_file;

pub fn install_module(
    module_name: &str,
    kernel_dir: &Path,
    dest_root: &Path,
    firmware_dirs: &[PathBuf],
    installed: &mut HashSet<PathBuf>,
) -> Result<()> {
    let kernel_ver = kernel_dir
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_else(|| module_name.to_string());

    let output = Command::new("modprobe")
        .args([
            "-S",
            &kernel_ver,
            "--show-depends",
            "--ignore-install",
            module_name,
        ])
        .output()
        .context("failed to run modprobe")?;

    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        anyhow::bail!("modprobe failed for {}: {}", module_name, stderr.trim());
    }

    let stdout = String::from_utf8_lossy(&output.stdout);
    for line in stdout.lines() {
        let path_str = match line.strip_prefix("insmod ") {
            Some(s) => s.trim(),
            None => continue,
        };

        let src = Path::new(path_str);
        let rel = src.strip_prefix("/").or_else(|_| src.strip_prefix(Path::new("/"))).unwrap_or(src);
        let dst = dest_root.join(rel);

        if installed.contains(&dst) {
            continue;
        }

        if let Some(parent) = dst.parent() {
            fs::create_dir_all(parent)?;
        }

        install_file(src, &dst)
            .with_context(|| format!("failed to install module file {}", src.display()))?;

        eprintln!("module: {}", dst.display());
        installed.insert(dst.clone());

        install_module_firmware(src, firmware_dirs, dest_root, installed)?;
    }

    Ok(())
}

fn install_module_firmware(
    module_path: &Path,
    firmware_dirs: &[PathBuf],
    dest_root: &Path,
    installed: &mut HashSet<PathBuf>,
) -> Result<()> {
    let output = Command::new("modinfo")
        .args(["-F", "firmware", &module_path.to_string_lossy()])
        .output()
        .context("modinfo failed")?;

    let stdout = String::from_utf8_lossy(&output.stdout);
    for fw_name in stdout.lines().map(str::trim).filter(|s| !s.is_empty()) {
        for fw_dir in firmware_dirs {
            let fw_src = fw_dir.join(fw_name);
            if !fw_src.exists() {
                continue;
            }
            let rel = fw_src.strip_prefix("/").or_else(|_| fw_src.strip_prefix(Path::new("/"))).unwrap_or(fw_src.as_path());
            let dst = dest_root.join(rel);
            if installed.contains(&dst) {
                break;
            }
            if let Some(parent) = dst.parent() {
                fs::create_dir_all(parent)?;
            }
            install_file(&fw_src, &dst)
                .with_context(|| format!("failed to install firmware {}", fw_src.display()))?;
            eprintln!("firmware: {}", dst.display());
            installed.insert(dst);
            break;
        }
    }

    Ok(())
}
