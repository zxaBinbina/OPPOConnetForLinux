//! Only download the images named by album.set. An album is not the
//! filesystem directory, which can include videos and private sidecars.
use super::{length, path_parts, Entry, Plan};
use crate::transfers::shared_item;
use anyhow::{anyhow, ensure, Result};
use serde_json::{json, Value};
use std::collections::HashSet;

const MAX_ITEMS: usize = 10_000;
const PAGE_SIZE: usize = 200;
const ROOT: &str = "/storage/emulated/0/";
const SCREENSHOTS: &str = "/storage/emulated/0/Pictures/Screenshots";
const OLD_SCREENSHOTS: &str = "/storage/emulated/0/DCIM/Screenshots";

fn is_photo(name: &str) -> bool {
    let Some((stem, ext)) = name.rsplit_once('.') else {
        return false;
    };
    !stem.is_empty()
        && !name.starts_with('.')
        && matches!(
            ext.to_ascii_lowercase().as_str(),
            "jpg"
                | "jpeg"
                | "gif"
                | "png"
                | "bmp"
                | "wbmp"
                | "webp"
                | "dng"
                | "cr2"
                | "nef"
                | "nrw"
                | "arw"
                | "rw2"
                | "orf"
                | "raf"
                | "pef"
                | "srw"
                | "heic"
                | "heif"
                | "avif"
        )
}

pub(crate) struct Album {
    bucket: String,
    count: usize,
    total: Option<usize>,
    entries: Vec<Entry>,
    paths: HashSet<String>,
}

impl Album {
    pub(crate) fn validate(root: &str, key: &str) -> Result<()> {
        let key = key.strip_suffix('/').unwrap_or(key);
        let relative = key.strip_prefix(ROOT).unwrap_or(key);
        ensure!(
            root.len() < 4096
                && shared_item(root)
                && path_parts(relative)
                && root.strip_prefix(ROOT) == Some(relative)
                && !relative.split('/').any(|p| p.starts_with('.')),
            "invalid picture bucket"
        );
        Ok(())
    }

    pub(crate) fn new(root: &str, bucket: &str) -> Result<Self> {
        Self::validate(root, bucket)?;
        Ok(Self {
            bucket: bucket.into(),
            count: 0,
            total: None,
            entries: vec![],
            paths: HashSet::new(),
        })
    }

    pub(crate) fn request(&self, device: &str, session: &str) -> Vec<u8> {
        json!({"api":"album.set","deviceId":device,"sessionId":session,
            "header":{"clientVersion":"1.0.0","apilevel":"1"},
            "body":{"deviceId":device,"pageNo":self.count/PAGE_SIZE+1,"pageName":1,"pageSize":PAGE_SIZE,
                    "sortOrder":0,"needThumbnail":false,"bucketKey":self.bucket}})
        .to_string().into_bytes()
    }

    /// Each page gets a fresh session ID. A changed total, repeated path or
    /// clamped last page means the gallery changed; never publish a partial album.
    pub(crate) fn advance(&mut self, device: &str, root: &str, packet: &Value) -> Result<bool> {
        let result = &packet["result"];
        let data = &result["data"];
        let success = |v: &Value| {
            matches!(
                v.as_u64().or_else(|| v.as_str()?.parse().ok()),
                Some(0 | 200)
            )
        };
        ensure!(
            success(&packet["statusCode"])
                && (result.get("code").is_none() || success(&result["code"]))
                && result["success"] != false
                && packet
                    .get("deviceId")
                    .is_none_or(|id| id.as_str().is_some_and(|s| s.eq_ignore_ascii_case(device))),
            "album lookup failed"
        );
        let rows = data["result"]
            .as_array()
            .ok_or_else(|| anyhow!("missing album rows"))?;
        let total = data["total"]
            .as_u64()
            .filter(|&n| n > 0 && n <= MAX_ITEMS as u64)
            .ok_or_else(|| anyhow!("invalid album size"))? as usize;
        ensure!(
            *self.total.get_or_insert(total) == total
                && self.count < total
                && data["pageNo"].as_u64() == Some((self.count / PAGE_SIZE + 1) as u64)
                && rows.len() == PAGE_SIZE.min(total - self.count),
            "inconsistent album page"
        );
        for row in rows {
            let path = row["filePath"]
                .as_str()
                .ok_or_else(|| anyhow!("album entry has no path"))?;
            let (parent, name) = path
                .rsplit_once('/')
                .ok_or_else(|| anyhow!("invalid album child"))?;
            // GalleryCompatR merges these two Android screenshot buckets.
            let merged = root == SCREENSHOTS && parent == OLD_SCREENSHOTS;
            ensure!(
                (parent == root || merged)
                    && path.len() < 4096
                    && path_parts(name)
                    && self.paths.insert(path.into())
                    && row["isFolder"] != true
                    && row["isDir"] != true
                    && row["fileType"] != "files",
                "unexpected album entry"
            );
            self.count += 1;
            if !is_photo(name) {
                continue;
            }
            let size = length(row).ok_or_else(|| anyhow!("missing album file size"))?;
            let relative = if merged {
                format!("DCIM/{name}")
            } else {
                name.to_owned()
            };
            self.entries.push(Entry {
                path: path.into(),
                relative,
                size: Some(size),
            });
        }
        Ok(self.count == total)
    }

    pub(crate) fn finish(self, root: &str, sender: &str, id: &str) -> Result<(Plan, String)> {
        ensure!(
            self.total == Some(self.count) && !self.entries.is_empty(),
            "empty or incomplete album"
        );
        let name = root.rsplit('/').next().unwrap().to_owned();
        Plan::request(name, self.entries, sender, id)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    const ROOT_DIR: &str = "/storage/emulated/0/DCIM/Camera";

    fn page(n: usize, total: usize, rows: Vec<Value>) -> Value {
        json!({"deviceId":"phone","statusCode":200,"result":{"code":0,
            "data":{"pageNo":n,"total":total,"result":rows}}})
    }

    #[test]
    fn a_complete_multipage_album_only_requests_photo_paths() -> Result<()> {
        let mut album = Album::new(ROOT_DIR, "DCIM/Camera/")?;
        let row = |i| json!({"filePath":format!("{ROOT_DIR}/图片 {i}.JPG"),"fileSize":12});
        for i in 1..=2 {
            let request: Value = serde_json::from_slice(&album.request("PHONE", "session"))?;
            assert_eq!(request["body"]["pageNo"], i);
            assert_eq!(request["body"]["bucketKey"], "DCIM/Camera/");
            assert_eq!(request["body"]["needThumbnail"], false);
            let start = (i - 1) * PAGE_SIZE;
            assert!(!album.advance(
                "PHONE",
                ROOT_DIR,
                &page(i, 402, (start..start + PAGE_SIZE).map(row).collect())
            )?);
        }
        assert!(album.advance(
            "PHONE",
            ROOT_DIR,
            &page(
                3,
                402,
                vec![
                    json!({"filePath":format!("{ROOT_DIR}/notes.txt")}),
                    json!({"filePath":format!("{ROOT_DIR}/pic.heic"),"fileSize":"456"})
                ]
            )
        )?);
        let (_, frame) = album.finish(ROOT_DIR, "Linux", "1234567890123456789")?;
        let payload: Value = serde_json::from_str(frame.split_once('?').unwrap().1)?;
        let files = payload["files"].as_array().unwrap();
        assert_eq!(files.len(), 401);
        assert!(files.iter().all(|f| f.get("isfolder").is_none()));
        assert!(!frame.contains("notes.txt"));
        assert!(frame.contains("pic.heic"));
        Ok(())
    }

    #[test]
    fn merged_screenshots_with_the_same_leaf_are_distinct() -> Result<()> {
        let mut album = Album::new(SCREENSHOTS, "Pictures/Screenshots/")?;
        let rows = [SCREENSHOTS, OLD_SCREENSHOTS]
            .map(|p| json!({"filePath":format!("{p}/shot.png"),"fileSize":20}));
        assert!(album.advance("phone", SCREENSHOTS, &page(1, 2, rows.to_vec()))?);
        let (plan, _) = album.finish(SCREENSHOTS, "Linux", "1234567890123456789")?;
        assert_eq!(plan.entries[0].relative, "shot.png");
        assert_eq!(plan.entries[1].relative, "DCIM/shot.png");
        Ok(())
    }

    #[test]
    fn refuse_changed_truncated_ambiguous_and_out_of_bucket_pages() -> Result<()> {
        for key in [
            "",
            "DCIM",
            "/DCIM/Camera",
            "DCIM/Camera//",
            "DCIM/../Camera",
            "../DCIM/Camera",
        ] {
            assert!(Album::new(ROOT_DIR, key).is_err());
        }
        for bad in [
            "Android/data",
            "Android/obb/pkg",
            ".private",
            "DCIM/../secret",
            "a//b",
            "a\\b",
            "x\ny",
        ] {
            assert!(Album::new(&format!("{ROOT}{bad}"), bad).is_err());
        }
        let new = || Album::new(ROOT_DIR, "DCIM/Camera").unwrap();
        let row = |name: &str| json!({"filePath":format!("{ROOT_DIR}/{name}"),"fileSize":7});
        let valid = page(1, 1, vec![row("pic.png")]);
        for (path, value) in [
            ("/statusCode", json!(404)),
            ("/deviceId", json!("other")),
            ("/result/code", json!(1)),
            ("/result/data/total", json!(2)),
            ("/result/data/total", json!(10001)),
            ("/result/data/pageNo", json!(2)),
            ("/result/data/result/0/fileSize", json!(-1)),
        ] {
            let mut bad = valid.clone();
            *bad.pointer_mut(path).unwrap() = value;
            assert!(new().advance("phone", ROOT_DIR, &bad).is_err());
        }
        for name in ["../secret.jpg", "hidden/pic.jpg", "x\n.jpg", "", "pic.jpg/"] {
            assert!(new()
                .advance("phone", ROOT_DIR, &page(1, 1, vec![row(name)]))
                .is_err());
        }
        let mut dup = new();
        assert!(dup
            .advance(
                "phone",
                ROOT_DIR,
                &page(1, 2, vec![row("a.png"), row("a.png")])
            )
            .is_err());
        let mut empty = new();
        assert!(empty.advance("phone", ROOT_DIR, &page(1, 1, vec![row("file.png.exe")]))?);
        assert!(empty.finish(ROOT_DIR, "Linux", "1").is_err());
        let mut stale = new();
        assert!(!stale.advance(
            "phone",
            ROOT_DIR,
            &page(1, 201, (0..200).map(|i| row(&format!("{i}.png"))).collect())
        )?);
        assert!(stale
            .advance(
                "phone",
                ROOT_DIR,
                &page(2, 202, vec![row("a.jpg"), row("b.jpg")])
            )
            .is_err());
        Ok(())
    }
}
