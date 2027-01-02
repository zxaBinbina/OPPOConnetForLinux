//! One-way Linux keyboard and pointer sharing over Oplus_KeyMouseLink.
//! An authenticated phone may return focus or report its display size. It
//! cannot drive the Linux desktop. All keyboard events come from a dedicated
//! local UI connection that exists only for the explicitly started session.
#[path = "key_mouse_drag.rs"]
mod drag;
pub(crate) use drag::is_drag;
pub(crate) use drag::Gesture;
#[path = "key_mouse_wire.rs"]
mod wire;

use crate::{databus::DataBusMsg, paths, usb::Link};
use anyhow::{anyhow, ensure, Result};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{collections::BTreeSet, net::IpAddr, time::Duration};
use tokio::{
    io::{AsyncBufReadExt, AsyncWrite, AsyncWriteExt, BufReader},
    net::{TcpListener, TcpStream, UnixStream},
    sync::{mpsc, watch},
    task::JoinHandle,
    time::{timeout, Instant},
};
use wire::{Codec, ENTER, IDENTITY, INPUT, PING, PONG, SYNC};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Start {
    instance: String,
    selection: u64,
    width: u32,
    height: u32,
    side: u8,
}

impl Start {
    fn parse(raw: &str, selection: Option<u64>) -> Result<Self> {
        let req: Self = serde_json::from_str(raw)?;
        ensure!(
            selection == Some(req.selection)
                && req.instance.len() == 16
                && req.instance.bytes().all(|c| c.is_ascii_hexdigit())
                && (64..=32768).contains(&req.width)
                && (64..=32768).contains(&req.height)
                && req.side <= 4,
            "invalid keyboard sharing target"
        );
        Ok(req)
    }

    fn primary(&self) -> u8 {
        if self.side == 4 {
            0
        } else {
            self.side
        }
    }

    fn permits(&self, side: u8) -> bool {
        self.side == side && side < 4 || self.side == 4 && side < 2
    }
}

pub struct Target<'a> {
    pub selection: Option<u64>,
    pub peer: [u8; 6],
    pub local_ip: IpAddr,
    pub phone_ip: IpAddr,
    pub mobile: &'a crate::store::Mobile,
    pub name: &'a str,
    pub usb: Option<&'a Link>,
    pub interactive: bool,
}

impl Target<'_> {
    fn offer(&self, port: u16, password: String, challenge: String) -> DataBusMsg {
        let body = json!({
            "connection_type": if self.usb.is_some() { 32 } else { 16 },
            "local_device_id": paths::device_id(), "local_device_name": self.name, "local_device_type": 1,
            "local_ip": self.local_ip, "remote_device_id": hex::encode_upper(self.peer),
            "remote_device_ip": self.phone_ip, "remote_device_name": self.mobile.name, "remote_device_type": self.mobile.kind,
            "mode": 0, "socket_port": port, "version": "17.100.15",
            "randomPwd": password, "testData": challenge,
        });
        let msg = json!({"client_id":-1,"msg_type":0,"msg_value":0,"msg_cmd":"pc_device_info","msg_body":body.to_string()});
        DataBusMsg::build_topic_data(
            paths::device_id_bytes(),
            self.peer,
            "Oplus_KeyMouseLink",
            "kms_ability_sync",
            &msg.to_string(),
            wire::millis(),
        )
    }
}

pub struct Session {
    task: JoinHandle<()>,
    instance: String,
    prompts: mpsc::Sender<Gesture>,
    interactive: watch::Sender<bool>,
    selection: u64,
    events: mpsc::Sender<drag::Message>,
    replies: mpsc::Receiver<DataBusMsg>,
}

impl Session {
    pub async fn start(raw: &str, target: Target<'_>) -> Result<(Self, DataBusMsg)> {
        let request = Start::parse(raw, target.selection)?;
        let path = paths::runtime_file(&format!("kms-{}.sock", request.instance));
        let ui = UnixStream::connect(path).await?;
        ensure!(
            ui.peer_cred()?.uid() == unsafe { libc::geteuid() },
            "invalid desktop owner"
        );
        let peer = target.phone_ip;
        ensure!(
            !peer.is_multicast()
                && !peer.is_unspecified()
                && (!peer.is_loopback() || target.usb.is_some_and(|link| link.loopback())),
            "invalid keyboard route"
        );
        let listener = TcpListener::bind((target.local_ip, 0)).await?;
        let port = listener.local_addr()?.port();
        let mapping = match target.usb {
            Some(link) if link.loopback() => Some(link.temporary_reverse(port).await?),
            _ => None,
        };
        let (codec, password, challenge) = Codec::new()?;
        let offer = target.offer(port, password, challenge);
        let (interactive, state) = watch::channel(target.interactive);
        let selection = request.selection;
        let (exchange, events, replies) = drag::Exchange::channels(target.peer, target.name);
        let prompts = exchange.prompts.clone();
        let instance = request.instance.clone();
        let id = hex::encode_upper(target.peer);
        let task = tokio::spawn(async move {
            let _mapping = mapping;
            // Closing the private UI stream always stops the listener. Failed
            // connections do not keep receiving keystrokes in the background.
            let mut state = state;
            let result = serve(
                ui, listener, peer, &id, request, codec, &mut state, exchange,
            )
            .await;
            if result.is_err() {
                tracing::warn!("Keyboard sharing stopped before normal completion");
            }
        });
        Ok((
            Self {
                task,
                instance,
                prompts,
                interactive,
                selection,
                events,
                replies,
            },
            offer,
        ))
    }

    pub fn drag(&self, text: &str, source: &str, selection: Option<u64>) {
        if Some(self.selection) == selection && *self.interactive.borrow() {
            if let Some(event) = drag::Message::parse(text, source) {
                let _ = self.events.try_send(event);
            }
        }
    }

    pub async fn next_reply(session: &mut Option<Self>) -> Option<(u64, DataBusMsg)> {
        let Some(session) = session else {
            return std::future::pending().await;
        };
        session
            .replies
            .recv()
            .await
            .map(|msg| (session.selection, msg))
    }

    pub fn display(&self, ready: bool) {
        self.interactive.send_if_modified(|old| {
            let changed = *old != ready;
            *old = ready;
            changed
        });
    }

    pub fn running(&self) -> bool {
        !self.task.is_finished()
    }

    pub fn live(&self, epoch: u64, instance: &str) -> bool {
        self.selection == epoch
            && self.instance == instance
            && self.running()
            && *self.interactive.borrow()
    }

    pub fn arm(&self, gesture: Gesture) -> Result<()> {
        ensure!(
            self.running()
                && *self.interactive.borrow()
                && gesture.pending()
                && self.prompts.try_send(gesture).is_ok(),
            "keyboard drop unavailable"
        );
        Ok(())
    }
}

impl Drop for Session {
    fn drop(&mut self) {
        self.task.abort();
    }
}

/// The phone reports display state changes on a separate KMS topic. Do not
/// let a lookalike command from an unrelated topic unlock the input channel.
pub fn screen(text: &str, device: &str) -> Option<bool> {
    if !text.contains("androidScreenInfo") || text.len() > 16384 {
        return None;
    }
    let data: Value = serde_json::from_str(text).ok()?;
    if data["dbs_msg_topic"]["dbs_topic_name"] != "Oplus_KeyMouseLink"
        || data["dbs_msg_from_device"]
            .as_str()
            .is_some_and(|s| !s.eq_ignore_ascii_case(device))
    {
        return None;
    }
    let inner = |v: &Value| {
        if let Some(s) = v.as_str() {
            serde_json::from_str::<Value>(s).ok()
        } else {
            Some(v.clone())
        }
    };
    let payload = inner(&data["dbs_msg_payload"])?;
    let value = inner(&payload["value"])?;
    if payload["key"] != "kms_ability_sync" || value["msg_cmd"] != "androidScreenInfo" {
        return None;
    }
    inner(&value["msg_body"])?["screenOn"].as_bool()
}

#[derive(Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
enum Command {
    DragEnter {
        id: String,
        side: u8,
        fraction: f64,
    },
    DragRelease {
        id: String,
    },
    DragCancel {
        id: String,
    },
    Enter {
        side: u8,
        fraction: f64,
    },
    Leave,
    Motion {
        x: i32,
        y: i32,
    },
    Button {
        button: u8,
        down: bool,
    },
    Key {
        vk: u8,
        down: bool,
    },
    Scroll {
        x: i32,
        y: i32,
    },
    Drop {
        task: String,
        decision: drag::Decision,
    },
    Stop,
}

#[derive(Default)]
struct Focus {
    active: bool,
    side: u8,
    buttons: BTreeSet<u8>,
    keys: BTreeSet<u8>,
}

fn key(code: u8, down: bool) -> Value {
    json!({"type":3,"pressed":down,"keyCode":code,"modifier":0,"platform":2})
}

fn click(button: u8, down: bool) -> Value {
    json!({"type":1,"buttonType":button,"pressed":down,"platform":2})
}

impl Focus {
    fn release(&mut self) -> Vec<Value> {
        self.active = false;
        let mut releases = Vec::new();
        for button in std::mem::take(&mut self.buttons) {
            releases.push(click(button, false));
        }
        for vk in std::mem::take(&mut self.keys) {
            releases.push(key(vk, false));
        }
        releases
    }

    fn translate(&mut self, action: Command) -> Option<Value> {
        if !self.active {
            return None;
        }
        let transition = |held: &mut BTreeSet<u8>, id, down| {
            if down {
                held.insert(id)
            } else {
                held.remove(&id)
            }
        };
        let clamp = |v: i32| v.clamp(-4096, 4096);
        match action {
            Command::Motion { x, y } if x != 0 || y != 0 => Some(json!({
                "type":if self.buttons.contains(&0){2}else{0}, "deltaX":clamp(x),"deltaY":clamp(y),"platform":2,
            })),
            Command::Button { button, down }
                if button < 3 && transition(&mut self.buttons, button, down) =>
            {
                Some(click(button, down))
            }
            Command::Key { vk, down } if vk > 0 && transition(&mut self.keys, vk, down) => {
                Some(key(vk, down))
            }
            Command::Scroll { x, y } if x != 0 || y != 0 => Some(json!({
                "type":5,"platform":2,"deltaX":clamp(x),"deltaY":clamp(y),
                "scrollPhase":0,"momentumPhase":0,"isContinuous":false,
            })),
            _ => None,
        }
    }
}

async fn notify(ui: &mut (impl AsyncWrite + Unpin), event: Value) -> Result<()> {
    let mut line = serde_json::to_vec(&event)?;
    line.push(b'\n');
    timeout(Duration::from_secs(1), ui.write_all(&line)).await??;
    Ok(())
}

async fn admit(
    listener: TcpListener,
    expected: IpAddr,
    id: &str,
    codec: &Codec,
) -> Result<TcpStream> {
    loop {
        let (mut socket, addr) = listener.accept().await?;
        if addr.ip() != expected {
            continue;
        }
        socket.set_nodelay(true)?;
        let (kind, hello) = timeout(Duration::from_secs(4), codec.read(&mut socket)).await??;
        ensure!(
            kind == IDENTITY && wire::identity(&hello, id),
            "keyboard identity not confirmed"
        );
        return Ok(socket);
    }
}

async fn serve(
    ui: UnixStream,
    listener: TcpListener,
    peer: IpAddr,
    id: &str,
    request: Start,
    mut codec: Codec,
    interactive: &mut watch::Receiver<bool>,
    mut exchange: drag::Exchange,
) -> Result<()> {
    let (reader, mut desktop) = ui.into_split();
    let mut commands = BufReader::new(reader).lines();
    notify(&mut desktop, json!({"event":"connecting"})).await?;
    let socket = tokio::select! {
        biased;
        _ = commands.next_line() => return Ok(()),
        result = timeout(Duration::from_secs(18),admit(listener, peer, id, &codec)) => match result {
            Ok(Ok(socket)) => socket,
            _ => {
                notify(&mut desktop, json!({"event":"unavailable"})).await?;
                return Ok(());
            }
        }
    };
    let (mut reader, mut phone) = socket.into_split();
    let incoming = codec.reader();
    codec
        .send(
            &mut phone,
            SYNC,
            wire::resolution(request.width, request.height),
        )
        .await?;
    codec
        .send(&mut phone, SYNC, wire::layout(request.primary()))
        .await?;
    let mut size = None;
    let mut focus = Focus::default();
    let mut gesture: Option<Gesture> = None;
    let mut moved = false;
    let mut heartbeat = tokio::time::interval(Duration::from_secs(5));
    heartbeat.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    let mut last_response = Instant::now();
    let mut last_ping = None;
    let mut ready = *interactive.borrow_and_update();
    loop {
        // Keep the in-progress network read alive across keyboard and timer
        // activity, including split headers received byte-by-byte.
        let frame = incoming.read(&mut reader);
        tokio::pin!(frame);
        loop {
            tokio::select! {
                Some(g) = exchange.local.recv() => {
                    if ready && *interactive.borrow() && size.is_some() && !focus.active && g.pending()
                        && gesture.is_none() && exchange.available() {
                        exchange.reset_gesture();
                        notify(&mut desktop,json!({"event":"drag_ready","id":g.ticket.id()})).await?;
                        gesture=Some(g);
                        moved=false;
                    } else {
                        notify(&mut desktop,exchange.cancel_local(&g)).await?;
                    }
                }
                _ = async {
                    if let Some(g) = &gesture {
                        g.ticket.terminated().await;
                    } else {
                        std::future::pending::<()>().await;
                    }
                } => {
                    if let Some(g) = gesture.take() {
                        if !*interactive.borrow() {return Ok(());}
                        notify(&mut desktop,exchange.cancel_local(&g)).await?;
                        for event in focus.release() {codec.send(&mut phone,INPUT,event).await?;}
                    }
                }
                Some(message) = exchange.incoming.recv() => {
                    if ready && *interactive.borrow() {
                        if let Some(g)=&gesture {
                            if message.ends(g) {
                                g.ticket.finish("rejected",None);
                            }
                            continue;
                        }
                        if let Some(event) = exchange.receive(message, focus.active && focus.buttons.contains(&0)) {
                            notify(&mut desktop,event).await?;
                        }
                    }
                }
                result = interactive.changed() => {
                    result?;
                    ready = *interactive.borrow_and_update();
                    if !ready {
                        // Never inject even a key-up after display off. Android
                        // releases the per-socket input state on disconnect.
                        notify(&mut desktop, json!({"event":"locked"})).await?;
                        return Ok(());
                    }
                    if size.is_some() {
                        notify(&mut desktop, json!({"event":"ready"})).await?;
                    }
                }
                result = &mut frame => {
                    let (kind, body) = result?;
                    match kind {
                        SYNC if body["sync_t"]=="resolution" => {
                            let (width,height) = wire::size(&body).ok_or_else(||anyhow!("bad phone size"))?;
                            if size.is_some_and(|s|s!=(width,height)) && gesture.is_some() {
                                if !*interactive.borrow() {return Ok(());}
                                let g=gesture.take().unwrap();
                                notify(&mut desktop,exchange.cancel_local(&g)).await?;
                                for event in focus.release() {codec.send(&mut phone,INPUT,event).await?;}
                            }
                            size = Some((width,height));
                            notify(&mut desktop,json!({"event":if ready {"ready"}else{"waiting"},
                                "width":width,"height":height})).await?;
                        }
                        ENTER if focus.active => {
                            if !*interactive.borrow() { return Ok(()); }
                            let held = gesture.is_none() && body["left_key"] == 1 && focus.buttons.contains(&0);
                            if let Some(g)=gesture.take() {
                                notify(&mut desktop,exchange.cancel_local(&g)).await?;
                            }
                            for event in focus.release() { codec.send(&mut phone,INPUT,event).await?; }
                            let fraction = wire::exit_fraction(&body,focus.side,size.unwrap_or((1,1)));
                            notify(&mut desktop,json!({"event":"returned","fraction":fraction})).await?;
                            if let Some(event) = exchange.crossing(held) {
                                notify(&mut desktop,event).await?;
                            }
                        }
                        PING => {
                            let tag=body["heartbeat_id"].as_i64().ok_or_else(||anyhow!("bad heartbeat"))?;
                            codec.send(&mut phone,PONG,json!({"heartbeat_id":tag})).await?;
                        }
                        PONG if last_ping.is_some() && body["heartbeat_id"].as_u64()==last_ping => {
                            last_response=Instant::now();
                            last_ping=None;
                        }
                        _ => {}
                    }
                    break;
                }
                _ = heartbeat.tick() => {
                    if let Some(g)=&gesture {
                        if !g.pending() {g.ticket.finish("timeout",None);}
                    }
                    if let Some(event) = exchange.expire() { notify(&mut desktop,event).await?; }
                    ensure!(last_response.elapsed()<Duration::from_secs(20),"keyboard heartbeat expired");
                    let tag = wire::millis();
                    last_ping=Some(tag);
                    codec.send(&mut phone,PING,json!({"heartbeat_id":tag})).await?;
                }
                line = commands.next_line() => {
                    let action = match line? {
                        Some(raw) if raw.len() <= 512 => serde_json::from_str(&raw)?,
                        _ => Command::Stop,
                    };
                    if !*interactive.borrow() && ready { return Ok(()); }
                    match action {
                        Command::Stop | Command::Leave => {
                            if let Some(g)=gesture.take(){
                                notify(&mut desktop,exchange.cancel_local(&g)).await?;
                            }
                            exchange.reset_gesture();
                            for event in focus.release() { codec.send(&mut phone,INPUT,event).await?; }
                            if matches!(action,Command::Stop) {return Ok(());}
                        }
                        Command::DragEnter{id,side,fraction} => {
                            if ready && !focus.active && size.is_some() && request.permits(side)
                                && (0.0..=1.0).contains(&fraction)
                                && gesture.as_ref().is_some_and(|g|g.pending() && g.ticket.id()==id) {
                                let mut enter=wire::enter(side,fraction);
                                enter["left_key"]=json!(1);
                                codec.send(&mut phone,SYNC,wire::layout(side)).await?;
                                codec.send(&mut phone,ENTER,enter).await?;
                                focus.side=side;
                                focus.active=true;
                                // ColorOS handles release without a preceding local
                                // click when the cursor crossed with left_key=1.
                                focus.buttons.insert(0);
                                notify(&mut desktop,json!({"event":"drag_entered","id":id})).await?;
                            }
                        }
                        Command::DragCancel{ref id} | Command::DragRelease{ref id} => {
                            if gesture.as_ref().is_some_and(|g|g.ticket.id()==id.as_str()) {
                                let g=gesture.take().unwrap();
                                if matches!(action,Command::DragRelease{..}) && moved && focus.active && g.release() {
                                    notify(&mut desktop,json!({"event":"drag_released","id":id})).await?;
                                } else {
                                    notify(&mut desktop,exchange.cancel_local(&g)).await?;
                                }
                                for event in focus.release() {codec.send(&mut phone,INPUT,event).await?;}
                            }
                        }
                        _ if gesture.is_some() => {
                            if gesture.as_ref().is_some_and(Gesture::pending) && matches!(action,Command::Motion{..}) {
                                if let Some(event)=focus.translate(action) {
                                    codec.send(&mut phone,INPUT,event).await?;
                                    moved=true;
                                }
                            }
                        }
                        Command::Enter {side,fraction} => {
                            if ready && size.is_some() && !focus.active && request.permits(side)
                                && (0.0..=1.0).contains(&fraction) {
                                exchange.reset_gesture();
                                codec.send(&mut phone,SYNC,wire::layout(side)).await?;
                                codec.send(&mut phone,ENTER,wire::enter(side,fraction)).await?;
                                focus.side=side;
                                focus.active=true;
                                notify(&mut desktop,json!({"event":"entered"})).await?;
                            }
                        }
                        Command::Drop{task, decision} if ready => {
                            if let Some(event) = exchange.answer(task,decision) {
                                notify(&mut desktop,event).await?;
                            }
                        }
                        _ if ready => {
                            if matches!(action, Command::Button{button:0,down:false}) {
                                exchange.reset_gesture();
                            }
                            if let Some(event) = focus.translate(action) {
                                codec.send(&mut phone,INPUT,event).await?;
                            }
                        }
                        _ => {}
                    }
                }
            }
        }
    }
}

#[cfg(test)]
#[path = "key_mouse_test.rs"]
mod tests;
