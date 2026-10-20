use std::path::Path;
use std::process::Command;

pub fn get_shared_libs(executable: &Path) -> Vec<String> {
    let output = match Command::new("ldd").arg(executable).output() {
        Ok(o) => o,
        Err(_) => return vec![],
    };

    let stdout = String::from_utf8_lossy(&output.stdout);
    let mut libs = Vec::new();

    for line in stdout.lines() {
        let line = line.trim();
        if let Some(pos) = line.find("=>") {
            let right = line[pos + 2..].trim();
            if right.is_empty() || right.starts_with("not found") {
                continue;
            }
            if let Some(path) = right.split_whitespace().next() {
                if path.starts_with('/') {
                    push_with_realpath(&mut libs, path);
                }
            }
        } else if line.starts_with('/') {
            if let Some(path) = line.split_whitespace().next() {
                push_with_realpath(&mut libs, path);
            }
        }
    }

    libs
}

fn push_with_realpath(libs: &mut Vec<String>, path: &str) {
    libs.push(path.to_string());
    if let Ok(real) = std::fs::canonicalize(path) {
        let real_str = real.to_string_lossy().into_owned();
        if real_str != path {
            libs.push(real_str);
        }
    }
}

