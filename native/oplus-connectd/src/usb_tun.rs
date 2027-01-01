//! Official O+ Connect `usbtun_ipv4` / `vgate0` virtual IP tunnel over USB ADB.
//!
//! Protocol (verified from macOS `O+Connect Service` + live ColorOS 17 `com.heytap.accessory`):
//! 1. Serial-scoped ADB forwards to `10157` (`ip_sync`) and `10156` (`usb_tunnel`).
//! 2. Connect to `127.0.0.1:10157`, send raw 15-byte `IpSyncPacket`:
//!      `[version=1, pc_ip(4B: 172.31.192.1), action=0(Sync), pc_pdid(6B), account_digest(3B)]`
//!    and read back the phone's 15-byte `IpSyncPacket` containing `phone_ip` (e.g. `172.31.228.54`)
//!    and `action=1(SyncAck)`.
//! 3. Configure a point-to-point route to this phone only on a private Linux TUN.
//! 4. Connect to `127.0.0.1:10156` and bidirectionally forward raw IPv4 packets framed as
//!    `[len: u16 LE][ipv4_packet]`.
//!
//! Requires `CAP_NET_ADMIN` on `oplus-connectd` (`sudo setcap cap_net_admin+ep target/release/oplus-connectd`).

use anyhow::{anyhow, Context, Result};
use std::fs::OpenOptions;
use std::net::Ipv4Addr;
use std::os::unix::fs::OpenOptionsExt;
use std::os::unix::io::{AsRawFd, RawFd};
use std::sync::Arc;
use tokio::io::unix::AsyncFd;
use tokio::io::{AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::TcpStream;
use tracing::{info, warn};

const TUN_DEV_NAME: &str = "oplus_usb0";
const PC_TUN_IP: [u8; 4] = [172, 31, 192, 1];

const TUNSETIFF: u64 = 0x4004_54ca;
const SIOCSIFFLAGS: u64 = 0x8914;
const SIOCSIFADDR: u64 = 0x8916;
const SIOCSIFDSTADDR: u64 = 0x8918;
const SIOCSIFNETMASK: u64 = 0x891c;
const SIOCSIFMTU: u64 = 0x8922;
const IFF_UP: i16 = 0x0001;
const IFF_RUNNING: i16 = 0x0040;
const IFF_TUN: i16 = 0x0001;
const IFF_NO_PI: i16 = 0x1000;
const AF_INET: u16 = 2;
const SOCK_DGRAM: i32 = 2;
const IFF_TUN_EXCL: i16 = 0x8000_u16 as i16;

#[repr(C)]
struct IfReqFlags {
    ifr_name: [u8; 16],
    ifr_flags: i16,
    _pad: [u8; 22],
}

#[repr(C)]
struct SockAddrIn {
    sin_family: u16,
    sin_port: u16,
    sin_addr: [u8; 4],
    sin_zero: [u8; 8],
}

#[repr(C)]
struct IfReqAddr {
    ifr_name: [u8; 16],
    ifr_addr: SockAddrIn,
    _pad: [u8; 8],
}

#[repr(C)]
struct IfReqMtu {
    ifr_name: [u8; 16],
    ifr_mtu: i32,
    _pad: [u8; 20],
}

extern "C" {
    fn socket(domain: i32, ty: i32, protocol: i32) -> i32;
    fn close(fd: i32) -> i32;
    fn ioctl(fd: i32, request: u64, ...) -> i32;
}

pub struct UsbTunHandle {
    pub phone_ip: Ipv4Addr,
    task: tokio::task::JoinHandle<()>,
}

impl Drop for UsbTunHandle {
    fn drop(&mut self) {
        // Unblock partial TCP frames and stalled writes on disconnect too.
        self.task.abort();
    }
}

fn open_linux_tun(ifname: &str) -> Result<std::fs::File> {
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .custom_flags(libc::O_NONBLOCK)
        .open("/dev/net/tun")
        .context("Failed to open /dev/net/tun")?;

    let mut ifr = IfReqFlags {
        ifr_name: [0u8; 16],
        ifr_flags: IFF_TUN | IFF_NO_PI | IFF_TUN_EXCL,
        _pad: [0u8; 22],
    };
    let bytes = ifname.as_bytes();
    let n = bytes.len().min(15);
    ifr.ifr_name[..n].copy_from_slice(&bytes[..n]);

    let rc = unsafe { ioctl(file.as_raw_fd(), TUNSETIFF, &mut ifr as *mut IfReqFlags) };
    if rc < 0 {
        let err = std::io::Error::last_os_error();
        return Err(anyhow!(
            "TUNSETIFF({ifname}) failed: {err} (grant CAP_NET_ADMIN via `sudo setcap cap_net_admin+ep target/release/oplus-connectd`)"
        ));
    }

    Ok(file)
}

fn configure_tun_interface(ifname: &str, pc_ip: Ipv4Addr, phone_ip: Ipv4Addr) -> Result<()> {
    let sock = unsafe { socket(AF_INET as i32, SOCK_DGRAM | libc::SOCK_CLOEXEC, 0) };
    if sock < 0 {
        return Err(anyhow!(
            "socket(AF_INET) failed: {}",
            std::io::Error::last_os_error()
        ));
    }
    let mut name = [0u8; 16];
    let nb = ifname.as_bytes();
    name[..nb.len().min(15)].copy_from_slice(&nb[..nb.len().min(15)]);

    let set_addr = |req: u64, octets: [u8; 4]| -> Result<()> {
        let mut ifr = IfReqAddr {
            ifr_name: name,
            ifr_addr: SockAddrIn {
                sin_family: AF_INET,
                sin_port: 0,
                sin_addr: octets,
                sin_zero: [0; 8],
            },
            _pad: [0; 8],
        };
        let rc = unsafe { ioctl(sock, req, &mut ifr as *mut IfReqAddr) };
        if rc < 0 {
            Err(anyhow!(
                "ioctl 0x{req:x} failed: {}",
                std::io::Error::last_os_error()
            ))
        } else {
            Ok(())
        }
    };

    let res = (|| -> Result<()> {
        set_addr(SIOCSIFADDR, pc_ip.octets())?;
        // A subnet route could redirect unrelated VPN or LAN traffic.
        set_addr(SIOCSIFNETMASK, [255; 4])?;
        set_addr(SIOCSIFDSTADDR, phone_ip.octets())?;
        let mut mtu = IfReqMtu {
            ifr_name: name,
            ifr_mtu: 1500,
            _pad: [0; 20],
        };
        let _ = unsafe { ioctl(sock, SIOCSIFMTU, &mut mtu as *mut IfReqMtu) };
        let mut fl = IfReqFlags {
            ifr_name: name,
            ifr_flags: IFF_UP | IFF_RUNNING,
            _pad: [0; 22],
        };
        let rc = unsafe { ioctl(sock, SIOCSIFFLAGS, &mut fl as *mut IfReqFlags) };
        if rc < 0 {
            return Err(anyhow!(
                "SIOCSIFFLAGS(UP) failed: {}",
                std::io::Error::last_os_error()
            ));
        }
        Ok(())
    })();

    unsafe {
        close(sock);
    }
    res
}

async fn run_ip_sync(
    pc_ip: [u8; 4],
    local_port: u16,
    identity: [u8; 6],
    digest: [u8; 3],
) -> Result<Ipv4Addr> {
    let mut stream = tokio::time::timeout(
        std::time::Duration::from_secs(3),
        TcpStream::connect(("127.0.0.1", local_port)),
    )
    .await
    .map_err(|_| anyhow!("ip_sync connect timeout on 127.0.0.1:10157"))??;
    let _ = stream.set_nodelay(true);

    // 15-byte IpSyncPacket: [ver=1, ip(4), action=0(Sync), pdid(6), digest(3)]
    let mut req = [0u8; 15];
    req[0] = 1;
    req[1..5].copy_from_slice(&pc_ip);
    req[5] = 0; // Sync
    req[6..12].copy_from_slice(&identity);
    req[12..15].copy_from_slice(&digest);
    stream.write_all(&req).await?;

    // The final three account bytes are optional on older peers.
    let mut response = [0u8; 12];
    tokio::time::timeout(
        std::time::Duration::from_secs(3),
        stream.read_exact(&mut response),
    )
    .await??;
    anyhow::ensure!(
        response[0] == 1 && response[5] == 1,
        "Unexpected USB ip_sync version or action"
    );
    let ip = Ipv4Addr::new(response[1], response[2], response[3], response[4]);
    anyhow::ensure!(
        ip.octets()[..2] == [172, 31] && ip.octets() != pc_ip,
        "Unexpected phone TUN address"
    );
    Ok(ip)
}

fn peer_packet(packet: &[u8], source: Ipv4Addr, target: Ipv4Addr) -> bool {
    packet.len() >= 20
        && packet[0] >> 4 == 4
        && (20..=packet.len()).contains(&((packet[0] & 0xf) as usize * 4))
        && usize::from(u16::from_be_bytes([packet[2], packet[3]])) == packet.len()
        && packet[12..16] == source.octets()
        && packet[16..20] == target.octets()
}

fn nonblock_read(fd: RawFd, buf: &mut [u8]) -> std::io::Result<usize> {
    let n = unsafe { libc::read(fd, buf.as_mut_ptr().cast(), buf.len()) };
    if n < 0 {
        Err(std::io::Error::last_os_error())
    } else {
        Ok(n as usize)
    }
}

fn nonblock_write(fd: RawFd, buf: &[u8]) -> std::io::Result<usize> {
    let n = unsafe { libc::write(fd, buf.as_ptr().cast(), buf.len()) };
    if n < 0 {
        Err(std::io::Error::last_os_error())
    } else {
        Ok(n as usize)
    }
}

/// Start the official `usbtun_ipv4` / `vgate0` tunnel over ADB ports `10157` (`ip_sync`) and `10156` (`usb_tunnel`).
pub async fn start_usb_tun(link: &crate::usb::Link) -> Result<UsbTunHandle> {
    // Fail fast before creating adb mappings when CAP_NET_ADMIN is absent.
    let pc_ip = Ipv4Addr::from(PC_TUN_IP);
    let tun_file = open_linux_tun(TUN_DEV_NAME)?;
    let digest = crate::account::local_digest()
        .and_then(|d| hex::decode(d).ok())
        .and_then(|d| d.try_into().ok())
        .unwrap_or([0; 3]);
    let phone_ip = run_ip_sync(
        PC_TUN_IP,
        link.forward(10157).await?,
        crate::paths::device_id_bytes(),
        digest,
    )
    .await?;
    configure_tun_interface(TUN_DEV_NAME, pc_ip, phone_ip)?;
    let data_port = link.forward(10156).await?;

    // Brief pause for phone's VpnService/TUN fd to attach to `10156`
    tokio::time::sleep(std::time::Duration::from_millis(150)).await;

    // 4. Connect to :10156 (`usb_tunnel`)
    let tcp = tokio::time::timeout(
        std::time::Duration::from_secs(3),
        TcpStream::connect(("127.0.0.1", data_port)),
    )
    .await
    .map_err(|_| anyhow!("usb_tunnel connect timeout on 127.0.0.1:10156"))??;
    let _ = tcp.set_nodelay(true);
    let (tcp_rd, mut tcp_wr) = tcp.into_split();

    // SAFETY: the owned File stays inside AsyncFd until both directions
    // are dropped. We only borrow its stable raw fd for individual syscalls.
    let tun_async = Arc::new(unsafe { AsyncFd::register(tun_file) }?);
    let tun_r = tun_async.clone();
    let egress = async move {
        let mut buf = vec![0u8; 65536];
        loop {
            let mut guard = tun_r.readable().await?;
            let Ok(n) = guard.try_io(|inner| nonblock_read(inner.as_raw_fd(), &mut buf)) else {
                continue;
            };
            let n = n?;
            if n == 0 {
                return Ok::<(), std::io::Error>(());
            }
            if !peer_packet(&buf[..n], pc_ip, phone_ip) {
                continue;
            }
            tcp_wr.write_u16_le(n as u16).await?;
            tcp_wr.write_all(&buf[..n]).await?;
        }
    };
    let ingress = async move {
        let mut tcp_rd = BufReader::with_capacity(65536, tcp_rd);
        let mut packet = vec![0u8; 65536];
        loop {
            let n = tcp_rd.read_u16_le().await? as usize;
            if n == 0 {
                return Ok::<(), std::io::Error>(());
            }
            tcp_rd.read_exact(&mut packet[..n]).await?;
            if !peer_packet(&packet[..n], phone_ip, pc_ip) {
                continue;
            }
            loop {
                let mut guard = tun_async.writable().await?;
                let Ok(written) =
                    guard.try_io(|inner| nonblock_write(inner.as_raw_fd(), &packet[..n]))
                else {
                    continue;
                };
                if written? != n {
                    return Err(std::io::ErrorKind::WriteZero.into());
                }
                break;
            }
        }
    };
    let task = tokio::spawn(async move {
        let result = tokio::select! { r=egress => r, r=ingress => r };
        if let Err(error) = result {
            warn!(%error,"USB tunnel stopped");
        }
    });
    info!("USB TUNNEL ACTIVE: {pc_ip} ({TUN_DEV_NAME}) <-> {phone_ip}");
    Ok(UsbTunHandle { phone_ip, task })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn usb_ip_sync_checks_framing_and_phone_address() {
        for (action, address, valid) in [
            (1, [172, 31, 228, 54], true),
            (2, [172, 31, 228, 54], false),
            (1, PC_TUN_IP, false),
            (1, [127, 0, 0, 1], false),
        ] {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let port = listener.local_addr().unwrap().port();
            let reply = async {
                let (mut client, _) = listener.accept().await.unwrap();
                let mut packet = [0u8; 15];
                client.read_exact(&mut packet).await.unwrap();
                assert_eq!(packet, [1, 172, 31, 192, 1, 0, 8, 8, 8, 8, 8, 8, 3, 3, 3]);
                packet[1..5].copy_from_slice(&address);
                packet[5] = action;
                client.write_all(&packet[..7]).await.unwrap();
                tokio::task::yield_now().await;
                client.write_all(&packet[7..]).await.unwrap();
            };
            let (res, ()) = tokio::join!(run_ip_sync(PC_TUN_IP, port, [8; 6], [3; 3]), reply);
            assert_eq!(res.ok(), valid.then(|| Ipv4Addr::from(address)));
        }
    }

    #[test]
    fn usb_tunnel_only_routes_the_two_endpoints() {
        let pc = Ipv4Addr::from(PC_TUN_IP);
        let phone = Ipv4Addr::new(172, 31, 230, 55);
        let mut packet = [0u8; 20];
        packet[0] = 0x45;
        packet[3] = 20;
        packet[12..16].copy_from_slice(&phone.octets());
        packet[16..20].copy_from_slice(&pc.octets());
        assert!(peer_packet(&packet, phone, pc));
        assert!(!peer_packet(&packet, pc, phone));
        assert!(!peer_packet(&packet[..17], phone, pc));
        packet[3] = 17;
        assert!(!peer_packet(&packet, phone, pc));
        packet[3] = 20;
        packet[16..20].copy_from_slice(&[192, 0, 2, 1]);
        assert!(!peer_packet(&packet, phone, pc));
    }
}
