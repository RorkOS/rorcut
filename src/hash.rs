use std::collections::HashSet;
use std::path::PathBuf;

#[allow(dead_code)]
pub type InstallSet = HashSet<PathBuf>;

#[allow(dead_code)]
pub fn is_installed(set: &InstallSet, path: &PathBuf) -> bool {
    set.contains(path)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_is_installed() {
        let mut set = InstallSet::new();
        let p = PathBuf::from("/bin/sh");
        assert!(!is_installed(&set, &p));
        set.insert(p.clone());
        assert!(is_installed(&set, &p));
    }
}

