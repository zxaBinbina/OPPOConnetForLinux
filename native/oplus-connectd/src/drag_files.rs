//! The two drag protocols use different transports, but the same public
//! storage, filename and size constraints apply to their manifests.
use serde::{Deserialize, Serialize};
use std::collections::HashSet;

#[derive(Deserialize, Serialize, PartialEq, Eq, Debug)]
pub struct File {
    pub uri: String,
    pub name: String,
    pub size: u64,
}

pub fn checked(files: Vec<File>) -> Option<Vec<File>> {
    if !(1..=16).contains(&files.len()) {
        return None;
    }
    let mut seen = HashSet::new();
    for file in &files {
        if !crate::transfers::shared_item(&file.uri)
            || file.uri.len() > 1024
            || file.name.len() > 255
            || file.uri.chars().any(|c| {
                c.is_control() || matches!(c, '\u{202a}'..='\u{202e}' | '\u{2066}'..='\u{2069}')
            })
            || file.uri.rsplit('/').next()? != file.name
            || !seen.insert(&file.uri)
            || file.size > i64::MAX as u64
        {
            return None;
        }
    }
    (serde_json::to_vec(&files).ok()?.len() <= 12 * 1024).then_some(files)
}
