use std::collections::HashSet;
use std::fs;
use std::path::{Path, PathBuf};
use crate::cli::InstallOpts;
use crate::copy::{install_dir, install_file};
use crate::deps::get_shared_libs;
use anyhow::{Context, Result};

pub fn run(opts: InstallOpts) -> Result<()> {
    let dest_root = &opts.dest_root;
    let sysroot = opts.sysroot.as_deref();
    let fw_dirs: Vec<PathBuf> = opts
        .firmware_dirs
        .as_deref()
        .map(|s| s.split(':').map(PathBuf::from).collect())
        .unwrap_or_else(|| vec![PathBuf::from("/lib/firmware")]);

    let mut installed: HashSet<PathBuf> = HashSet::new();
    let mut log_entries: Vec<String> = Vec::new();

    for source in &opts.sources {
        if opts.module {
            let kernel_dir = opts
                .kernel_dir
                .as_deref()
                .unwrap_or_else(|| Path::new("/lib/modules"));
            crate::kernel::install_module(
                source,
                kernel_dir,
                dest_root,
                &fw_dirs,
                &mut installed,
            )?;
            continue;
        }

        let src = resolve_source(source, sysroot);

        if !src.exists() && !src.is_symlink() {
            if opts.optional {
                continue;
            }
            anyhow::bail!("not found: {}", src.display());
        }

        install_entry(&src, dest_root, &mut installed, &mut log_entries, opts.resolve_deps)
            .with_context(|| format!("failed to install {}", src.display()))?;
    }

    if let Some(log_path) = &opts.log_install {
        let content = log_entries.join("\n") + "\n";
        fs::write(log_path, content)?;
    }

    Ok(())
}

fn install_entry(
    src: &Path,
    dest_root: &Path,
    installed: &mut HashSet<PathBuf>,
    log: &mut Vec<String>,
    resolve_deps: bool,
) -> Result<()> {
    let rel = src.strip_prefix("/").unwrap_or(src);
    let dst = dest_root.join(rel);

    if installed.contains(&dst) {
        return Ok(());
    }

    if let Some(parent) = dst.parent() {
        fs::create_dir_all(parent)
            .with_context(|| format!("mkdir {}", parent.display()))?;
    }

    if src.is_dir() && !src.is_symlink() {
        install_dir(src, &dst)?;
    } else {
        install_file(src, &dst)?;
    }

    log.push(dst.display().to_string());
    installed.insert(dst);

    if resolve_deps && src.is_file() && !src.is_symlink() {
        for lib in get_shared_libs(src) {
            let lib_path = PathBuf::from(&lib);
            let lib_rel = lib_path.strip_prefix("/").unwrap_or(&lib_path);
            let lib_dst = dest_root.join(lib_rel);
            if installed.contains(&lib_dst) {
                continue;
            }
            if !lib_path.exists() {
                continue;
            }
            if let Some(parent) = lib_dst.parent() {
                fs::create_dir_all(parent)?;
            }
            install_file(&lib_path, &lib_dst)?;
            log.push(lib_dst.display().to_string());
            installed.insert(lib_dst);
        }
    }

    Ok(())
}

fn resolve_source(source: &str, sysroot: Option<&Path>) -> PathBuf {
    let src = Path::new(source);
    if let Some(root) = sysroot {
        if src.is_absolute() {
            return root.join(src.strip_prefix("/").unwrap_or(src));
        }
    }
    src.to_path_buf()
}

