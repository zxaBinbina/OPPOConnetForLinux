//! Legacy in-band OAF file delivery. Publish only a complete file, even if
//! the phone disconnects before its final data frame or repeats a filename.
use crate::oshare_transfer::DownloadStage;
use anyhow::{ensure, Result};
use serde_json::{json, Value};
use std::fs::{self, File};
use std::io::Write;
use std::path::PathBuf;

pub(super) struct IncomingFile {
    pub profile: String,
    trans_id: i64,
    name: String,
    size: u64,
    received: u64,
    destination: PathBuf,
    file: File,
    stage: DownloadStage,
}

impl IncomingFile {
    pub fn begin(
        profile: String,
        offer: &Value,
        destination: PathBuf,
    ) -> Result<(Option<Self>, Vec<Vec<u8>>)> {
        let trans_id = offer["transId"].as_i64().unwrap_or(1);
        let raw = offer["fileName"].as_str().unwrap_or("received_file.bin");
        let name = raw.rsplit(['/', '\\']).next().unwrap_or("");
        ensure!(
            !matches!(name, "." | ".." | "")
                && name.len() <= 255
                && !name.chars().any(char::is_control),
            "invalid filename"
        );
        // Missing size must not be conflated with an explicit empty file.
        let size = offer["fileSize"]
            .as_u64()
            .or_else(|| offer["fileSize"].as_str()?.parse().ok())
            .ok_or_else(|| anyhow::anyhow!("missing file size"))?;
        fs::create_dir_all(&destination)?;
        let stage = DownloadStage::new(&destination)?;
        let file = stage.create_payload()?;
        let incoming = Self {
            profile,
            trans_id,
            name: name.to_owned(),
            size,
            received: 0,
            destination,
            file,
            stage,
        };
        let mut replies = vec![json!({
            "msgId":"filetransfer-setup-rsp", "transId":trans_id, "result":"ok", "reason":0,
            "maxWindowSize":65536, "flowControlFlag":0, "fileName":name
        })
        .to_string()
        .into_bytes()];
        if size == 0 {
            replies.push(incoming.complete()?);
            Ok((None, replies))
        } else {
            Ok((Some(incoming), replies))
        }
    }

    pub fn append(mut self, data: &[u8]) -> Result<(Option<Self>, Vec<Vec<u8>>)> {
        ensure!(
            data.len() as u64 <= self.size - self.received,
            "file longer than offer"
        );
        self.file.write_all(data)?;
        self.received += data.len() as u64;
        if self.received == self.size {
            Ok((None, vec![self.complete()?]))
        } else {
            Ok((Some(self), vec![]))
        }
    }

    fn complete(mut self) -> Result<Vec<u8>> {
        self.file.flush()?;
        ensure!(
            self.file.metadata()?.len() == self.size,
            "file length mismatch"
        );
        self.stage
            .publish_file(&self.destination, &self.name, self.size)?;
        Ok(
            json!({"msgId":"filetransfer-complete-rsp", "transId":self.trans_id,
            "result":"ok", "reason":0, "fileName":self.name})
            .to_string()
            .into_bytes(),
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::oshare::OShareRouter;

    struct Temp(PathBuf);
    impl Temp {
        fn new() -> Self {
            let dir =
                std::env::temp_dir().join(format!("oppo-legacy-{:016x}", rand::random::<u64>()));
            fs::create_dir(&dir).unwrap();
            Self(dir)
        }
        fn begin(&self, size: Value) -> Result<(Option<IncomingFile>, Vec<Vec<u8>>)> {
            IncomingFile::begin(
                "legacy".into(),
                &json!({"transId":15, "fileName":"资料.txt", "fileSize":size}),
                self.0.clone(),
            )
        }
    }
    impl Drop for Temp {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn disconnect_oversize_and_missing_size_leave_no_output() -> Result<()> {
        let temp = Temp::new();
        let (partial, _) = temp.begin(json!(6))?.0.unwrap().append(b"xyz")?;
        assert!(!temp.0.join("资料.txt").exists());
        drop(partial);
        assert!(temp.begin(json!(2))?.0.unwrap().append(b"xyz").is_err());
        assert!(temp.begin(Value::Null).is_err());
        assert_eq!(fs::read_dir(&temp.0)?.count(), 0);
        Ok(())
    }

    #[test]
    fn empty_files_and_json_data_publish_without_overwriting() -> Result<()> {
        let temp = Temp::new();
        let (pending, replies) = temp.begin(json!(0))?;
        assert!(pending.is_none());
        assert_eq!(replies.len(), 2);
        assert_eq!(fs::metadata(temp.0.join("资料.txt"))?.len(), 0);
        let mut router = OShareRouter::default();
        router.register_service("legacy", &[1, 2], &[100, 101]);
        router.register_service("other", &[3], &[102]);
        router.active_rx = temp.begin(json!("4"))?.0;
        assert!(router.handle_data(3, b"no").is_empty());
        assert!(router.handle_data(2, b"{}").is_empty());
        let replies = router.handle_data(2, b"[]");
        assert_eq!(replies.len(), 1);
        assert_eq!(serde_json::from_slice::<Value>(&replies[0])?["transId"], 15);
        assert_eq!(fs::read(temp.0.join("资料 (1).txt"))?, b"{}[]");
        assert_eq!(fs::read_dir(&temp.0)?.count(), 2);
        Ok(())
    }
}
