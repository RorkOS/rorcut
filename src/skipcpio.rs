use std::fs;
use std::io::{self, Write};
use crate::cli::SkipcpioOpts;
use anyhow::{bail, Result};

pub fn run(opts: SkipcpioOpts) -> Result<()> {
    let data = fs::read(&opts.file)?;

    if data.len() < 6 {
        bail!("file too small to be a CPIO archive");
    }

    let magic = &data[..6];
    if magic != b"070701" && magic != b"070702" {
        bail!("not a CPIO newc archive");
    }

    let offset = skip_first_archive(&data)?;

    if offset < data.len() {
        io::stdout().lock().write_all(&data[offset..])?;
    } else {
        io::stdout().lock().write_all(&data)?;
    }

    Ok(())
}

fn skip_first_archive(data: &[u8]) -> Result<usize> {
    let mut pos = 0usize;

    loop {
        if pos + 110 > data.len() {
            bail!("truncated CPIO archive at offset {}", pos);
        }

        let magic = &data[pos..pos + 6];
        if magic != b"070701" && magic != b"070702" {
            bail!("invalid CPIO magic at offset {}", pos);
        }

        let filesize = parse_hex8(&data[pos + 54..pos + 62])? as usize;
        let namesize = parse_hex8(&data[pos + 94..pos + 102])? as usize;

        let name_start = pos + 110;
        let name_end = name_start + namesize;
        let is_trailer = data
            .get(name_start..name_end)
            .map(|n| n.starts_with(b"TRAILER!!!"))
            .unwrap_or(false);

        let header_name = 110 + namesize;
        let header_name_padded = (header_name + 3) & !3;
        let data_padded = (filesize + 3) & !3;

        pos += header_name_padded + data_padded;

        if is_trailer {
            pos = (pos + 511) & !511;
            return Ok(pos);
        }
    }
}

fn parse_hex8(s: &[u8]) -> Result<u64> {
    let s = std::str::from_utf8(s)?;
    Ok(u64::from_str_radix(s, 16)?)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_parse_hex8() {
        assert_eq!(parse_hex8(b"0000000A").unwrap(), 10);
        assert_eq!(parse_hex8(b"00000100").unwrap(), 256);
        assert_eq!(parse_hex8(b"FFFFFFFF").unwrap(), 4294967295);
        assert!(parse_hex8(b"ZZZZZZZZ").is_err());
    }

    #[test]
    fn test_skip_first_archive_invalid() {
        assert!(skip_first_archive(b"short").is_err());
        assert!(skip_first_archive(&[0u8; 120]).is_err());
    }
}
