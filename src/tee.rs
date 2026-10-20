use std::io::{self, Read, Write};
use std::sync::mpsc;
use std::thread;
use std::time::Duration;

pub fn tee(output_file: &str, timeout_ms: u64) -> io::Result<()> {
    let mut file = std::fs::OpenOptions::new()
        .create(true)
        .write(true)
        .truncate(true)
        .open(output_file)?;

    let stdout = io::stdout();
    let mut out = stdout.lock();

    if timeout_ms == 0 {
        let mut buf = [0u8; 65536];
        let stdin = io::stdin();
        let mut handle = stdin.lock();
        loop {
            let n = match handle.read(&mut buf) {
                Ok(0) => break,
                Ok(n) => n,
                Err(e) => return Err(e),
            };
            file.write_all(&buf[..n])?;
            out.write_all(&buf[..n])?;
        }
        return Ok(());
    }

    let (tx, rx) = mpsc::sync_channel::<Vec<u8>>(64);
    let timeout = Duration::from_millis(timeout_ms);

    thread::spawn(move || {
        let mut buf = [0u8; 65536];
        let stdin = io::stdin();
        let mut handle = stdin.lock();
        loop {
            match handle.read(&mut buf) {
                Ok(0) => {
                    let _ = tx.send(vec![]);
                    break;
                }
                Ok(n) => {
                    if tx.send(buf[..n].to_vec()).is_err() {
                        break;
                    }
                }
                Err(_) => break,
            }
        }
    });

    loop {
        match rx.recv_timeout(timeout) {
            Ok(data) if data.is_empty() => break,
            Ok(data) => {
                file.write_all(&data)?;
                out.write_all(&data)?;
            }
            Err(mpsc::RecvTimeoutError::Timeout) => {
                eprintln!("timed out after {} ms of inactivity", timeout_ms);
                std::process::exit(1);
            }
            Err(mpsc::RecvTimeoutError::Disconnected) => break,
        }
    }

    Ok(())
}

