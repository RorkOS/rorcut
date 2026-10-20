use std::fs;
use std::io::{self, BufRead, BufWriter, Read, Write};
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use crate::cli::CpioOpts;
use std::os::unix::ffi::{OsStrExt, OsStringExt};
use anyhow::Result;

pub fn run(opts: CpioOpts) -> Result<()> {
    let out_file = fs::File::create(&opts.output)?;
    let mut out = BufWriter::new(out_file);

    let owner = parse_owner(opts.owner.as_deref());
    let mtime_override = opts.mtime;

    let stdin = io::stdin();
    let mut paths: Vec<PathBuf> = if opts.null_delim {
        read_null_delimited(stdin.lock())?
    } else {
        stdin
            .lock()
            .split(b'\n')
            .map(|res| {
                res.map(|line| {
                    let trimmed = if line.ends_with(b"\r") {
                        &line[..line.len() - 1]
                    } else {
                        &line[..]
                    };
                    PathBuf::from(std::ffi::OsString::from_vec(trimmed.to_vec()))
                })
            })
            .collect::<Result<_, _>>()?
    };

    if opts.reproducible {
        paths.sort();
    }

    let mut ino: u64 = 1;

    if let Some(align) = opts.data_align {
        if align > 1 {
            out.write_all(&vec![0u8; align as usize])?;
        }
    }

    for path in &paths {
        if path.as_os_str().is_empty() {
            continue;
        }
        let meta = match fs::symlink_metadata(path) {
            Ok(m) => m,
            Err(e) => {
                eprintln!("warning: {}: {}", path.display(), e);
                continue;
            }
        };
        write_entry(&mut out, path, &meta, ino, owner, mtime_override)?;
        ino += 1;
    }

    write_trailer(&mut out)?;

    Ok(())
}

fn write_entry<W: Write>(
    out: &mut W,
    path: &Path,
    meta: &fs::Metadata,
    ino: u64,
    owner: Option<(u32, u32)>,
    mtime_override: Option<u32>,
) -> Result<()> {
    let (uid, gid) = owner.unwrap_or((meta.uid(), meta.gid()));
    let mtime = mtime_override.map(|m| m as u64).unwrap_or(meta.mtime() as u64);

    let ft = meta.file_type();

    let (filesize, link_target): (u64, Option<Vec<u8>>) = if ft.is_symlink() {
        let target = fs::read_link(path)?;
        let bytes = target.into_os_string().into_vec();
        let len = bytes.len() as u64;
        (len, Some(bytes))
    } else if ft.is_file() {
        (meta.size(), None)
    } else {
        (0, None)
    };

    let name_bytes = {
        let mut v = path.as_os_str().as_bytes().to_vec();
        v.push(0);
        v
    };
    let namesize = name_bytes.len() as u64;

    let dev = meta.dev() as libc::dev_t;
    let rdev = meta.rdev() as libc::dev_t;
    let devmajor = libc::major(dev) as u64;
    let devminor = libc::minor(dev) as u64;
    let rdevmajor = libc::major(rdev) as u64;
    let rdevminor = libc::minor(rdev) as u64;

    let header = format!(
        "070701{:08X}{:08X}{:08X}{:08X}{:08X}{:08X}{:08X}{:08X}{:08X}{:08X}{:08X}{:08X}00000000",
        ino,
        meta.mode(),
        uid,
        gid,
        meta.nlink(),
        mtime,
        filesize,
        devmajor,
        devminor,
        rdevmajor,
        rdevminor,
        namesize,
    );

    out.write_all(header.as_bytes())?;
    out.write_all(&name_bytes)?;

    let hn_len = 110 + namesize as usize;
    let name_pad = (4 - hn_len % 4) % 4;
    if name_pad > 0 {
        out.write_all(&[0u8; 4][..name_pad])?;
    }

    let data_written: u64 = if let Some(target) = link_target {
        out.write_all(&target)?;
        target.len() as u64
    } else if ft.is_file() && filesize > 0 {
        let mut f = fs::File::open(path)?;
        io::copy(&mut f, out)?
    } else {
        0
    };

    if data_written > 0 {
        let data_pad = (4 - data_written as usize % 4) % 4;
        if data_pad > 0 {
            out.write_all(&[0u8; 4][..data_pad])?;
        }
    }

    Ok(())
}

fn write_trailer<W: Write>(out: &mut W) -> Result<()> {
    let name = b"TRAILER!!!\0";
    let namesize = name.len();

    let header = format!(
        "070701{:08X}{:08X}{:08X}{:08X}{:08X}{:08X}{:08X}{:08X}{:08X}{:08X}{:08X}{:08X}00000000",
        0u32, 0u32, 0u32, 0u32, 1u32, 0u32, 0u32, 0u32, 0u32, 0u32, 0u32, namesize,
    );

    out.write_all(header.as_bytes())?;
    out.write_all(name)?;

    let hn_len = 110 + namesize;
    let pad = (4 - hn_len % 4) % 4;
    if pad > 0 {
        out.write_all(&[0u8; 4][..pad])?;
    }

    Ok(())
}

fn parse_owner(s: Option<&str>) -> Option<(u32, u32)> {
    let s = s?;
    let mut parts = s.splitn(2, ':');
    let uid: u32 = parts.next()?.parse().ok()?;
    let gid: u32 = parts.next().and_then(|g| g.parse().ok()).unwrap_or(uid);
    Some((uid, gid))
}

fn read_null_delimited<R: Read>(mut reader: R) -> Result<Vec<std::path::PathBuf>> {
    let mut data = Vec::new();
    reader.read_to_end(&mut data)?;
    Ok(data
        .split(|&b| b == 0)
        .filter(|s| !s.is_empty())
        .map(|s| std::path::PathBuf::from(std::ffi::OsString::from_vec(s.to_vec())))
        .collect())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_parse_owner_valid() {
        assert_eq!(parse_owner(Some("1000:1000")), Some((1000, 1000)));
        assert_eq!(parse_owner(Some("0:0")), Some((0, 0)));
        assert_eq!(parse_owner(Some("500")), Some((500, 500)));
    }

    #[test]
    fn test_parse_owner_invalid() {
        assert_eq!(parse_owner(None), None);
        assert_eq!(parse_owner(Some("abc")), None);
    }

    #[test]
    fn test_write_trailer() {
        let mut buf = Vec::new();
        assert!(write_trailer(&mut buf).is_ok());
        assert!(buf.starts_with(b"070701"));
        assert!(buf.windows(10).any(|w| w == b"TRAILER!!!"));
    }
}

