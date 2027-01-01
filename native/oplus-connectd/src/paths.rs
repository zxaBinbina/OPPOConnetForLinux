//! Project-scoped Linux paths and a stable local protocol identity.
use rand::RngCore;
use std::path::PathBuf;
use std::sync::OnceLock;

pub fn config_dir() -> PathBuf {
    std::env::var_os("OPPO_CONFIG_DIR").map(PathBuf::from).unwrap_or_else(|| {
        std::env::var_os("XDG_CONFIG_HOME")
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from(std::env::var_os("HOME").unwrap_or_default()).join(".config"))
            .join("oppo-connect-linux")
    })
}

pub fn runtime_dir() -> PathBuf {
    std::env::var_os("OPPO_RUNTIME_DIR").map(PathBuf::from).unwrap_or_else(|| {
        std::env::var_os("XDG_RUNTIME_DIR").map(PathBuf::from)
            .unwrap_or_else(|| config_dir().join("run"))
            .join("oppo-connect-linux")
    })
}

pub fn runtime_file(name: &str) -> PathBuf {
    runtime_dir().join(name)
}

pub fn preferences_path() -> PathBuf {
    config_dir().join("config.json")
}

pub fn download_dir() -> PathBuf {
    if let Some(dir) = std::env::var_os("OPPO_DOWNLOAD_DIR").filter(|dir| !dir.is_empty()) {
        return PathBuf::from(dir);
    }
    let setting = config_dir().join("download-directory.json");
    if let Some(name) = std::fs::read(setting).ok()
        .and_then(|bytes| serde_json::from_slice::<String>(&bytes).ok())
        .filter(|s| s.starts_with('/') && !s.split('/').any(|c| c == "..")
            && !s.bytes().any(|b| b < 32))
    {
        return PathBuf::from(name);
    }
    std::env::var_os("OPPO_DEFAULT_DOWNLOAD_DIR").map(PathBuf::from).unwrap_or_else(|| {
        PathBuf::from(std::env::var_os("HOME").unwrap_or_default()).join("Downloads").join("O+Connect")
    })
}

pub fn initialize() -> std::io::Result<()> {
    use std::os::unix::fs::PermissionsExt;
    for dir in [config_dir(), runtime_dir()] {
        std::fs::create_dir_all(&dir)?;
        std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700))?;
    }
    // Pairing keys, local IPC and OShare credentials stay private to this user.
    unsafe extern "C" { fn umask(mask: u32) -> u32; }
    unsafe { umask(0o077); }
    Ok(())
}

pub fn device_id() -> &'static str {
    static ID: OnceLock<String> = OnceLock::new();
    ID.get_or_init(|| {
        std::fs::create_dir_all(config_dir()).expect("Cannot create local device configuration");
        let path = config_dir().join("device-id.txt");
        if let Ok(value) = std::fs::read_to_string(&path) {
            let value = value.trim();
            if value.len() == 12 && value.bytes().all(|b| b.is_ascii_hexdigit()) {
                return value.to_uppercase();
            }
        }
        let mut bytes = [0u8; 6];
        rand::thread_rng().fill_bytes(&mut bytes);
        bytes[0] = (bytes[0] | 2) & !1;
        let value = hex::encode_upper(bytes);
        std::fs::write(path, &value).expect("Cannot persist local O+ Connect device identity");
        value
    })
}

pub fn device_id_bytes() -> [u8; 6] {
    let mut bytes = [0u8; 6];
    hex::decode_to_slice(device_id(), &mut bytes).expect("Valid persisted device ID");
    bytes
}

pub fn epi_uuid() -> String {
    let value = device_id().repeat(3);
    format!("{}-{}-{}-{}-{}", &value[..8], &value[8..12], &value[12..16], &value[16..20], &value[20..32])
}

/// Publish a complete snapshot in one rename, including the first write.
pub fn write_private(path: &std::path::Path, text: &str) -> std::io::Result<()> {
    use std::io::Write;
    use std::os::unix::fs::OpenOptionsExt;
    if let Some(dir) = path.parent() { std::fs::create_dir_all(dir)?; }
    let tmp = path.with_extension(format!("{}.tmp", rand::random::<u64>()));
    let mut out = std::fs::OpenOptions::new().write(true).create_new(true).mode(0o600).open(&tmp)?;
    let result = out.write_all(text.as_bytes()).and_then(|_| std::fs::rename(&tmp, path));
    if result.is_err() { let _ = std::fs::remove_file(&tmp); }
    result
}
