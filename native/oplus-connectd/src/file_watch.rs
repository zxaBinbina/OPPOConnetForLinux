//! OShare's file.recently.list controls an observer. Its unsolicited
//! messages are invalidation hints, not file-list responses or transfers.
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    path::Path,
    time::{Duration, Instant},
};

const TTL: Duration = Duration::from_secs(18);

#[derive(Default)]
pub struct Watch {
    viewers: HashMap<u64, (u64, Instant)>,
    listening: Option<u16>,
}

impl Watch {
    pub fn request(&mut self, arg: &str, selected: Option<u64>, now: Instant) {
        let mut words = arg.split_whitespace();
        let (Some(epoch), Some(token), Some(action), None) =
            (words.next(), words.next(), words.next(), words.next())
        else {
            return;
        };
        let (Ok(epoch), Ok(token)) = (epoch.parse::<u64>(), u64::from_str_radix(token, 16)) else {
            return;
        };
        if Some(epoch) != selected || token == 0 {
            return;
        }
        match action {
            "on" if self.viewers.len() < 16 || self.viewers.contains_key(&token) => {
                self.viewers.insert(token, (epoch, now));
            }
            "off" => {
                self.viewers.remove(&token);
            }
            _ => {}
        }
    }

    pub fn sync(
        &mut self,
        device: &str,
        selected: Option<u64>,
        ready: bool,
        sid: Option<u16>,
        now: Instant,
    ) -> Option<(u16, Vec<u8>)> {
        self.viewers.retain(|_, (epoch, seen)| {
            ready && Some(*epoch) == selected && now.saturating_duration_since(*seen) < TTL
        });
        let previous = self.listening;
        self.listening = sid.filter(|_| !self.viewers.is_empty());
        if previous == self.listening
            || previous.is_some() && previous != sid && self.listening.is_none()
        {
            return None;
        }
        let sid = sid?;
        let kind = if self.listening.is_some() { 1 } else { 2 };
        let request = json!({"api":"file.recently.list","deviceId":device,
            "sessionId":format!("observer-{:016x}",rand::random::<u64>()),
            "body":{"type":kind,"deviceId":device},"header":{"clientVersion":"1.0.0","apilevel":"1"}});
        Some((sid, request.to_string().into_bytes()))
    }

    pub fn event(
        &self,
        device: &str,
        selected: Option<u64>,
        sid: u16,
        data: &[u8],
        now: Instant,
    ) -> Option<String> {
        let epoch = selected?;
        if self.listening != Some(sid)
            || data.len() > 1024 * 1024
            || !self
                .viewers
                .values()
                .any(|(owner, seen)| *owner == epoch && now.saturating_duration_since(*seen) < TTL)
        {
            return None;
        }
        let packet: Value = serde_json::from_slice(data).ok()?;
        if packet["api"] != "file.recently.list"
            || packet["statusCode"] != 200
            || packet.get("deviceId").is_some_and(|id| {
                !id.as_str()
                    .is_some_and(|s| s.is_empty() || s.eq_ignore_ascii_case(device))
            })
        {
            return None;
        }
        let result = &packet["result"];
        let code = result["notify"].as_u64()?;
        if !matches!(code, 1 | 2 | 4..=7) {
            return None;
        }
        let mut folders = vec![];
        for field in ["file", "source"] {
            if result[field].is_null() {
                continue;
            }
            let path = result[field]["filePath"].as_str()?;
            if path.len() > 4096
                || path.chars().any(char::is_control)
                || !(crate::transfers::shared_item(path) || path == "/storage/emulated/0")
            {
                return None;
            }
            if let Some(parent) = Path::new(path).parent().and_then(Path::to_str) {
                if !folders.contains(&parent) && path != "/storage/emulated/0" {
                    folders.push(parent);
                }
            }
            // Bulk refreshes refer to the directory itself.
            if result[field]["fileType"] == "files"
                || result[field]["fileType"] == "folder"
                || path == "/storage/emulated/0"
            {
                folders.push(path);
            }
        }
        if folders.is_empty() {
            return None;
        }
        Some(
            json!({"api":"file.recently.list","deviceId":device,"selection":epoch,
            "changedFolders":folders})
            .to_string(),
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const ID: &str = "02AABBCCDDEE";
    #[test]
    fn one_monitor_per_connection_and_expiry_releases_phone_observer() {
        let t = Instant::now();
        let mut watch = Watch::default();
        let control = |w: &mut Watch, epoch, ready, sid, now| {
            w.sync(ID, epoch, ready, sid, now).map(|(s, bytes)| {
                let req: Value = serde_json::from_slice(&bytes).unwrap();
                assert_eq!(req["api"], "file.recently.list");
                assert_eq!(req["deviceId"], ID);
                (s, req["body"]["type"].as_u64().unwrap())
            })
        };
        let epoch = Some(5);
        watch.request("4 1 on", epoch, t);
        assert_eq!(control(&mut watch, epoch, true, Some(10), t), None);
        watch.request("5 1 on", epoch, t);
        assert_eq!(control(&mut watch, epoch, true, Some(10), t), Some((10, 1)));
        watch.request("5 2 on", epoch, t);
        watch.request("5 1 off", epoch, t);
        assert_eq!(control(&mut watch, epoch, true, Some(10), t), None);
        assert_eq!(control(&mut watch, epoch, true, Some(11), t), Some((11, 1)));
        assert_eq!(
            control(&mut watch, epoch, true, Some(11), t + TTL),
            Some((11, 2))
        );
        assert_eq!(control(&mut watch, epoch, true, Some(11), t + TTL), None);
        for (selected, ready) in [(None, true), (Some(6), true), (epoch, false)] {
            watch.request("5 ffff on", epoch, t);
            assert_eq!(control(&mut watch, epoch, true, Some(10), t), Some((10, 1)));
            assert_eq!(
                control(&mut watch, selected, ready, Some(10), t),
                Some((10, 2))
            );
        }
    }

    #[test]
    fn file_moves_only_invalidate_folders_for_the_current_control_session() {
        let t = Instant::now();
        let mut watch = Watch::default();
        watch.request("3 a0 on", Some(3), t);
        watch.sync(ID, Some(3), true, Some(12), t);
        let message = json!({"api":"file.recently.list","statusCode":200,"sessionId":"",
            "result":{"notify":2,"file":{"filePath":"/storage/emulated/0/目标/item.png","thumbnailData":"PRIVATE"},
            "source":{"filePath":"/storage/emulated/0/Download/item.png"}}});
        let input = message.to_string();
        let response = watch.event(ID, Some(3), 12, input.as_bytes(), t).unwrap();
        assert_eq!(
            serde_json::from_str::<Value>(&response).unwrap(),
            json!({
            "api":"file.recently.list","deviceId":ID,"selection":3,"changedFolders":["/storage/emulated/0/目标","/storage/emulated/0/Download"]})
        );
        assert!(watch.event(ID, Some(3), 10, input.as_bytes(), t).is_none());
        assert!(watch.event(ID, Some(4), 12, input.as_bytes(), t).is_none());
        assert!(watch
            .event(ID, Some(3), 12, input.as_bytes(), t + TTL)
            .is_none());
        for bad in [
            input.replace("目标", ".."),
            input.replace("200", "403"),
            input.replace("recently.list", "category.query"),
            input.replace("\"notify\":2", "\"notify\":9"),
        ] {
            assert!(watch.event(ID, Some(3), 12, bad.as_bytes(), t).is_none());
        }
    }
}
