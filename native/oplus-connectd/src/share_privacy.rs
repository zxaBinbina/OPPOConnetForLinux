//! Coordinate the separate Linux capture, notification and Qt processes.
//! Advisory locks have no contents and are released on process death. Do
//! not remove the lock files: overlapping sessions must see the same inode.
use serde_json::Value;
use std::{
    fs::{File, OpenOptions},
    io,
    os::unix::fs::OpenOptionsExt,
    path::Path,
    time::Duration,
};

const SHARING: &str = "screen-sharing.lock";
const VISIBLE: &str = "phone-notices.lock";

fn open(path: &Path, create: bool) -> io::Result<File> {
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(create)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    if !file.metadata()?.is_file() {
        return Err(io::Error::other("invalid screen-sharing state"));
    }
    Ok(file)
}

fn held(path: &Path) -> bool {
    match open(path, false) {
        Ok(file) => {
            if file.try_lock().is_ok() {
                return false;
            }
            // Two readers can briefly probe at the same time. Retry once
            // before discarding a live notification or waiting for a popup.
            std::thread::yield_now();
            file.try_lock().is_err()
        }
        Err(error) => error.kind() != io::ErrorKind::NotFound,
    }
}

fn hold(path: &Path) -> io::Result<File> {
    let file = open(path, true)?;
    if file.try_lock_shared().is_err() {
        std::thread::yield_now();
        file.try_lock_shared()?;
    }
    Ok(file)
}

fn enabled(settings: &Value) -> bool {
    settings["castScreenSettingMap"]["linux"]["hideNotificationsWhileSharing"] != false
}

fn configured() -> bool {
    std::fs::read(crate::paths::preferences_path())
        .ok()
        .and_then(|data| serde_json::from_slice::<Value>(&data).ok())
        .is_none_or(|settings| enabled(&settings))
}

pub fn suppressed() -> bool {
    held(&crate::paths::runtime_file(SHARING)) && configured()
}

pub fn visible() -> io::Result<File> {
    hold(&crate::paths::runtime_file(VISIBLE))
}

async fn enter(dir: &Path, protect: bool) -> io::Result<File> {
    let session = hold(&dir.join(SHARING))?;
    if protect {
        // The display side holds its own lock through CloseNotification and
        // dismissal of any open Qt reply. Do not start streaming in that gap.
        let path = dir.join(VISIBLE);
        tokio::time::timeout(Duration::from_secs(5), async {
            while held(&path) {
                tokio::time::sleep(Duration::from_millis(40)).await;
            }
        })
        .await
        .map_err(|_| io::Error::new(io::ErrorKind::TimedOut, "phone notices still visible"))?;
    }
    Ok(session)
}

pub async fn start() -> io::Result<File> {
    let dir = crate::paths::runtime_dir();
    std::fs::create_dir_all(&dir)?;
    enter(&dir, configured()).await
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[tokio::test]
    async fn overlapping_capture_sessions_wait_for_dismissal_and_release_on_drop() {
        let dir = std::env::temp_dir().join(format!("share-notice-{}", rand::random::<u64>()));
        std::fs::create_dir(&dir).unwrap();
        let sharing = dir.join(SHARING);
        assert!(!held(&sharing));
        let toast = hold(&dir.join(VISIBLE)).unwrap();
        let app = hold(&dir.join(VISIBLE)).unwrap();
        let pending = tokio::spawn({
            let dir = dir.clone();
            async move { enter(&dir, true).await.unwrap() }
        });
        tokio::task::yield_now().await;
        assert!(held(&sharing));
        drop(toast);
        tokio::time::sleep(Duration::from_millis(70)).await;
        assert!(!pending.is_finished());
        let unprotected = enter(&dir, false).await.unwrap();
        drop(app);
        let first = pending.await.unwrap();
        let second = enter(&dir, true).await.unwrap();
        drop(first);
        drop(unprotected);
        assert!(held(&sharing));
        drop(second);
        assert!(!held(&sharing));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn privacy_is_default_and_only_an_explicit_false_disables_it() {
        assert!(enabled(&Value::Null));
        for v in [
            json!(false),
            json!(true),
            json!("false"),
            json!(0),
            Value::Null,
        ] {
            assert_eq!(
                enabled(
                    &json!({"castScreenSettingMap":{"linux":{"hideNotificationsWhileSharing":v}}})
                ),
                v != false
            );
        }
    }
}
