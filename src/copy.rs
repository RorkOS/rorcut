use std::fs;
use std::io::{self, Write};
use std::os::unix::fs::{symlink, MetadataExt, OpenOptionsExt};
use std::os::unix::io::AsRawFd;
use std::path::Path;
use libc::fchown;

pub fn install_file(src: &Path, dst: &Path) -> io::Result<()> {
    let metadata = fs::symlink_metadata(src)?;
    let file_type = metadata.file_type();

    if file_type.is_symlink() {
        let target = fs::read_link(src)?;
        return symlink(target, dst);
    }

    let src_fd = fs::File::open(src)?;
    let mut open_opts = fs::OpenOptions::new();
    open_opts.create(true).truncate(true).write(true);
    open_opts.mode((metadata.mode() & 0o777) as u32);
    let dst_fd = open_opts.open(dst)?;

    if try_clone(src_fd.as_raw_fd(), dst_fd.as_raw_fd()).unwrap_or(false) {
    } else {
        let mut src_buf = io::BufReader::new(&src_fd);
        let mut dst_buf = io::BufWriter::new(&dst_fd);
        io::copy(&mut src_buf, &mut dst_buf)?;
        dst_buf.flush()?;
    }

    let times = [
        libc::timespec {
            tv_sec: metadata.atime() as i64,
            tv_nsec: metadata.atime_nsec() as _,
        },
        libc::timespec {
            tv_sec: metadata.mtime() as i64,
            tv_nsec: metadata.mtime_nsec() as _,
        },
    ];
    unsafe { libc::futimens(dst_fd.as_raw_fd(), times.as_ptr()); }
    if unsafe { libc::geteuid() == 0 } {
        let _ = unsafe { fchown(dst_fd.as_raw_fd(), metadata.uid(), metadata.gid()) };
    }
    drop(dst_fd);
    drop(src_fd);
    Ok(())
}

fn try_clone(src_fd: i32, dst_fd: i32) -> io::Result<bool> {
    const FICLONE: u64 = 0x40049409;
    match unsafe { libc::ioctl(dst_fd, FICLONE, src_fd) } {
        0 => Ok(true),
        _ => {
            let e = io::Error::last_os_error();
            if e.raw_os_error() == Some(libc::EOPNOTSUPP)
                || e.kind() == io::ErrorKind::InvalidInput
            {
                Ok(false)
            } else {
                Err(e)
            }
        }
    }
}

pub fn install_dir(_src: &Path, dst: &Path) -> io::Result<()> {
    fs::create_dir_all(dst)?;
    Ok(())
}
