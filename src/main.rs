use clap::Parser;

mod cli;
mod copy;
mod cpio;
mod deps;
mod error;
mod hash;
mod install;
mod kernel;
mod skipcpio;
mod tee;

#[derive(Parser)]
#[command(name = "rcpio", about = "Next-gen initramfs builder")]
struct Opts {
    #[clap(subcommand)]
    command: Commands,
}

#[derive(clap::Subcommand)]
enum Commands {
    Install(cli::InstallOpts),
    Skipcpio(cli::SkipcpioOpts),
    Tee(cli::TeeOpts),
    Cpio(cli::CpioOpts),
}

fn main() -> anyhow::Result<()> {
    env_logger::init();
    let opts = Opts::parse();
    match opts.command {
        Commands::Install(o) => install::run(o),
        Commands::Skipcpio(o) => skipcpio::run(o),
        Commands::Tee(o) => tee::tee(&o.output.to_string_lossy(), o.timeout.unwrap_or(0))
            .map_err(anyhow::Error::from),
        Commands::Cpio(o) => cpio::run(o),
    }
}

