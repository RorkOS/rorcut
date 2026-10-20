use clap::Parser;
use std::path::PathBuf;

#[derive(Parser, Debug)]
pub struct InstallOpts {
    #[arg(short = 'D', long = "destrootdir")]
    pub dest_root: PathBuf,

    #[arg(short = 'r', long = "sysrootdir")]
    pub sysroot: Option<PathBuf>,

    #[arg(short = 'R', long = "resolve-deps")]
    pub resolve_deps: bool,

    #[arg(short = 'm', long = "module")]
    pub module: bool,

    #[arg(short = 'L', long = "loginstall")]
    pub log_install: Option<PathBuf>,

    #[arg(short = 'H', long = "hostonly")]
    pub hostonly: bool,

    #[arg(short = 'o', long = "optional")]
    pub optional: bool,

    #[arg(long = "kerneldir")]
    pub kernel_dir: Option<PathBuf>,

    #[arg(long = "firmwaredirs")]
    pub firmware_dirs: Option<String>,

    #[arg(short = 'a', long = "all")]
    pub all: bool,

    pub sources: Vec<String>,
}

#[derive(Parser, Debug)]
pub struct SkipcpioOpts {
    pub file: PathBuf,
}

#[derive(Parser, Debug)]
pub struct TeeOpts {
    #[arg(short = 't', long = "timeout-ms")]
    pub timeout: Option<u64>,
    pub output: PathBuf,
}

#[derive(Parser, Debug)]
pub struct CpioOpts {
    #[arg(long = "data-align")]
    pub data_align: Option<u32>,
    #[arg(long = "owner")]
    pub owner: Option<String>,
    #[arg(long = "mtime")]
    pub mtime: Option<u32>,
    #[arg(long = "reproducible")]
    pub reproducible: bool,
    #[arg(long = "null")]
    pub null_delim: bool,
    pub output: PathBuf,
}

