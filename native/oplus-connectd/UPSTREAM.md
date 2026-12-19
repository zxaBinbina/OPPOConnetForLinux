# Native protocol backend

Source: <https://github.com/RuriMeiko/oplus-connect-linux>

Revision: `4114491019c040ac26dd5c3af23160ae68055a10`

Imported path: `crates/oplus-connectd`, under the included MIT license.
This project derives from <https://github.com/Reiux/oplus-connect-linux>.

The upstream backend implements SCP/UKEY2 pairing, OAF/DataBus, OShare,
Wayland clipboard and Linux D-Bus notifications in Rust. Its GPUI frontend,
Electron shim, macOS resources and installation scripts are not included.

Local changes are tracked here in Git. The Linux launcher provides the actual
LAN address, Wi-Fi SSID, hostname, private configuration and runtime paths.
Protocol support in this source is not evidence that a feature works with our
OnePlus Ace 5 Ultra / ColorOS 16 test device; see `reports/当前进展.md`.
