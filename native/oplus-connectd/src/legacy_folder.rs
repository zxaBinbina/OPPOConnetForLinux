//! Older file managers use file.list.search. Picture albums use album.set
//! on every version. Keep a path map from the validated list of children.
//! A subsequent manifest must account for every listed child exactly once.
use super::{DownloadStage, Ticket};
use anyhow::{anyhow, ensure, Result};
use serde_json::Value;
use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};

#[derive(Debug)]
struct Entry {
    path: String,
    relative: String,
    size: Option<u64>,
}

#[derive(Debug)]
pub(crate) struct Plan {
    name: String,
    entries: Vec<Entry>,
    ids: HashMap<String, usize>,
}

pub(super) struct Target {
    pub directory: PathBuf,
    pub name: String,
    pub expected: Option<u64>,
}

pub(super) struct Assembly {
    stage: DownloadStage,
    name: String,
    pub targets: Vec<Target>,
}

fn length(item: &Value) -> Option<u64> {
    let v = item.get("size").or_else(|| item.get("fileSize"))?;
    v.as_u64().or_else(|| v.as_str()?.parse().ok())
}

fn path_parts(path: &str) -> bool {
    !path.is_empty()
        && path.len() < 4096
        && path.split('/').count() <= 128
        && !path.contains('\\')
        && !path.chars().any(char::is_control)
        && path
            .split('/')
            .all(|p| !matches!(p, "" | "." | "..") && p.len() <= 255)
}

impl Plan {
    pub(crate) fn from_listing(
        root: &str,
        listing: &Value,
        sender: &str,
        id: &str,
    ) -> Result<(Self, String)> {
        ensure!(
            root.starts_with('/') && path_parts(&root[1..]),
            "invalid phone root"
        );
        let name = root.rsplit('/').next().unwrap().to_owned();
        let success = |v: &Value| {
            v.is_null()
                || matches!(
                    v.as_u64().or_else(|| v.as_str()?.parse().ok()),
                    Some(0 | 200)
                )
        };
        let result = &listing["result"];
        ensure!(
            success(&listing["statusCode"])
                && success(&listing["status"])
                && success(&result["code"])
                && result["success"] != false,
            "folder lookup failed"
        );
        let data = &result["result"];
        let decoded;
        let map = if let Some(text) = data.as_str() {
            ensure!(text.len() <= 8 * 1024 * 1024, "folder reply too large");
            decoded = serde_json::from_str::<Value>(text)?;
            &decoded
        } else {
            data
        };
        let mut entries = Vec::new();
        let mut seen = HashSet::new();
        for list in map
            .as_object()
            .ok_or_else(|| anyhow!("missing folder listing"))?
            .values()
        {
            let Some(children) = list.as_array() else {
                continue;
            };
            for file in children {
                ensure!(entries.len() < 10000, "too many files in legacy folder");
                let path = file["filePath"]
                    .as_str()
                    .ok_or_else(|| anyhow!("missing file path"))?;
                let relative = path
                    .strip_prefix(root)
                    .and_then(|p| p.strip_prefix('/'))
                    .ok_or_else(|| anyhow!("file outside selected phone folder"))?;
                ensure!(
                    path_parts(relative) && seen.insert(relative) && file["isFolder"] != true,
                    "invalid or duplicate file in listing"
                );
                entries.push(Entry {
                    path: path.to_owned(),
                    relative: relative.to_owned(),
                    size: length(file),
                });
            }
        }
        ensure!(!entries.is_empty(), "legacy phone returned no files");
        Self::request(name, entries, sender, id)
    }

    fn request(
        name: String,
        entries: Vec<Entry>,
        sender: &str,
        id: &str,
    ) -> Result<(Self, String)> {
        use crate::oshare::OShareRouter;
        let paths: Vec<_> = entries.iter().map(|e| e.path.clone()).collect();
        let payload = OShareRouter::download_payload(&paths, sender, Some(id), false);
        let ids = payload["files"]
            .as_array()
            .unwrap()
            .iter()
            .enumerate()
            .map(|(i, file)| (file["fileId"].as_str().unwrap().to_owned(), i))
            .collect();
        let message = format!("action:1:downloadRequest?{payload}");
        ensure!(message.len() <= 8 * 1024 * 1024, "folder request too large");
        Ok((Self { name, entries, ids }, message))
    }

    pub(super) fn assemble(self, files: &[Value], parent: &Path) -> Result<Assembly> {
        ensure!(
            files.len() == self.entries.len(),
            "incomplete folder manifest"
        );
        let mut by_path = HashMap::new();
        let mut by_name = HashMap::new();
        for (index, item) in self.entries.iter().enumerate() {
            by_path.insert(item.path.as_str(), index);
            let name = item.relative.rsplit('/').next().unwrap();
            by_name
                .entry(name)
                .and_modify(|i| *i = None)
                .or_insert(Some(index));
        }
        let mut used = HashSet::new();
        let mut ids = HashSet::new();
        fs::create_dir_all(parent)?;
        let stage = DownloadStage::new(parent)?;
        let mut targets = Vec::new();
        for file in files {
            ensure!(
                file["isFolder"] != true && file["isfolder"] != true,
                "unexpected folder"
            );
            let id = super::file_identifier(file);
            ensure!(
                super::valid_query_id(&id) && ids.insert(id.clone()),
                "duplicate or missing transfer id"
            );
            let path = file["filePath"].as_str().filter(|s| !s.is_empty());
            let name = file["fileName"]
                .as_str()
                .or_else(|| file["name"].as_str())
                .map(|s| s.rsplit('/').next().unwrap());
            let identity = self.ids.get(&id).copied();
            let index = if let Some(path) = path {
                let index = *by_path
                    .get(path)
                    .ok_or_else(|| anyhow!("unlisted phone path"))?;
                ensure!(
                    identity.is_none_or(|i| i == index),
                    "mismatched phone file id"
                );
                index
            } else if let Some(index) = identity {
                index
            } else {
                name.and_then(|n| by_name.get(n).copied().flatten())
                    .ok_or_else(|| anyhow!("ambiguous phone filename"))?
            };
            ensure!(used.insert(index), "duplicate folder child");
            let item = &self.entries[index];
            let relative = Path::new(&item.relative);
            let leaf = relative.file_name().unwrap().to_str().unwrap();
            ensure!(name.is_none_or(|n| n == leaf), "mismatched filename");
            let size = length(file);
            ensure!(
                size.zip(item.size).is_none_or(|(a, b)| a == b),
                "changed file size"
            );
            let directory = stage.0.join("payload").join(relative.parent().unwrap());
            fs::create_dir_all(&directory)?;
            targets.push(Target {
                directory,
                name: leaf.to_owned(),
                expected: item.size.or(size),
            });
        }
        Ok(Assembly {
            stage,
            name: self.name,
            targets,
        })
    }
}

#[path = "album_download.rs"]
mod album;
pub(crate) use album::Album;

impl Assembly {
    pub(super) fn publish(self, parent: &Path, bytes: u64, ticket: &Ticket) -> Result<String> {
        let (path, _) = self
            .stage
            .publish(parent, &self.name, false, true, bytes, Some(ticket))?;
        Ok(path.file_name().unwrap().to_string_lossy().into_owned())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn reject_escaped_ambiguous_or_incomplete_legacy_folders() -> Result<()> {
        let parent = DownloadStage::new(&std::env::temp_dir())?;
        let root = "/storage/emulated/0/test";
        let plan = |a: &str, b: &str| {
            Plan::from_listing(
                root,
                &json!({"result":{"result":{"items":[{"filePath":a},{"filePath":b}]}}}),
                "PC",
                "1000000000000000000",
            )
        };
        let a = format!("{root}/aa/x");
        let b = format!("{root}/bb/x");
        for other in [
            a.clone(),
            format!("{root}/../x"),
            format!("{root}2/x"),
            format!("{root}/a//x"),
            format!("{root}/bad\\name"),
        ] {
            assert!(plan(&a, &other).is_err());
        }
        let x = json!({"fileId":"x","name":"x"});
        let y = json!({"fileId":"y","name":"x"});
        assert!(plan(&a, &b)?
            .0
            .assemble(&[x.clone(), y], &parent.0)
            .is_err());
        assert!(plan(&a, &b)?.0.assemble(&[x], &parent.0).is_err());
        assert_eq!(fs::read_dir(&parent.0)?.count(), 0);
        Ok(())
    }
}
