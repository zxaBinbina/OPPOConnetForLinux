"""Socket and session ownership for the Linux SDK receiver."""
import errno
import ipaddress
import socket
import time
from collections import Counter
from secrets import compare_digest

from remote_protocol import MAX_DATAGRAM, ProtocolError
from remote_sdk_data import desktop_status_reply
from remote_sdk_direct import SdkDirectPeers
from remote_sdk_endpoints import parse_sdk_endpoints
from remote_sdk_files import RemoteFileReceiver
from remote_sdk_protocol import ClientBootstrap, FORWARD_SERVER_HINT, PEER_CONNECT_REQUEST
from remote_sdk_relay import SdkRelayPeer, relay_request
from remote_sdk_routes import ForwardServerHint, IPv4Route, PeerConnectOffer
from remote_sdk_sound import RemoteSoundSender
from remote_sdk_udp import SdkUdpControl
from remote_session import ProtocolGap


class SdkReceiverBackend:
    def __init__(self, capture_factory, *, clock=time.monotonic, downloads=None, sound_capture_factory=None):
        self.capture_factory, self.clock = capture_factory, clock
        self.sock = self.control = self.direct = None
        self.request_pending = False
        self.relays = {}
        self.endpoints = ()
        self.events = Counter()
        self.file_receiver_factory = None
        self.sound_sender_factory = None
        self.sound_sender = None
        if downloads is not None:
            self.file_receiver_factory = lambda: RemoteFileReceiver(downloads, allowed=lambda: self.active)
        if sound_capture_factory is not None:
            def new_sound_sender():
                self.sound_sender = RemoteSoundSender(allowed=lambda: self.active, capture=sound_capture_factory())
                return self.sound_sender
            self.sound_sender_factory = new_sound_sender

    @property
    def ready(self):
        client = self.control.client if self.control is not None else None
        return bool(client and client.registered and client.result.route_number
                    and client.result.public_port and not client.result.public_address.is_unspecified)

    @property
    def active(self):
        return bool((self.direct and self.direct.active) or any(relay.active for relay in self.relays.values()))

    def _data_reply(self, data):
        return desktop_status_reply(data, allow_files=self.file_receiver_factory is not None and self.active,
                                    set_sound_mute=self._set_sound_mute)

    def _set_sound_mute(self, mute):
        if self.active and self.sound_sender is not None:
            self.sound_sender.set_muted(mute)
            self.events["sound_mute_requested" if mute else "sound_unmute_requested"] += 1

    def open(self, registration, *, lan_addresses=()):
        bootstrap = ClientBootstrap.from_registration(registration)
        endpoints = parse_sdk_endpoints(bootstrap.addresses)
        for endpoint in endpoints:
            if endpoint.transport != "udp":
                continue
            try:
                records = socket.getaddrinfo(endpoint.host, endpoint.port, socket.AF_INET, socket.SOCK_DGRAM)
                peer = records[0][4]
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
                    route.connect(peer)
                    control_address = route.getsockname()[0]
            except OSError:
                continue
            local_address = control_address
            if lan_addresses and control_address not in lan_addresses:
                local_address = lan_addresses[0]
            # A tunnel may carry server traffic while the phone sends its
            # handshake to the physical LAN address on the same UDP port.
            bind_address = "0.0.0.0" if local_address != control_address else local_address
            return self.open_socket(registration, peer, local_address, bind_address=bind_address)
        raise ProtocolGap("no IPv4 SDK UDP control route available")

    def open_socket(self, registration, peer, local_address, *, bind_address=None):
        if self.sock is not None:
            raise ProtocolError("SDK receiver is already open")
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            bind_address = bind_address or local_address
            self.endpoints = parse_sdk_endpoints(ClientBootstrap.from_registration(registration).addresses)
            try:
                self.sock.bind((bind_address, 15152))
            except OSError as error:
                if error.errno != errno.EADDRINUSE:
                    raise
                self.sock.bind((bind_address, 0))
            self.sock.setblocking(False)
            self.control = SdkUdpControl(self.sock, peer, listen_address=local_address,
                                         keep_bound_on_peer_close=lambda: self.request_pending and self.active)
            self.control.start(registration, int(self.clock() * 1000))
            self.direct = SdkDirectPeers(self.sock, self.control.client.registry, self.capture_factory,
                                         clock=self.clock, events=self.events, join_relay=self._join_relay,
                                         data_reply=self._data_reply, file_receiver_factory=self.file_receiver_factory,
                                         sound_sender_factory=self.sound_sender_factory)
        except Exception:
            self.close()
            raise

    def start(self, registration, command, event):
        if not self.ready or event not in (1, 5):
            raise ProtocolGap("desktop SDK session unavailable")
        owner = str(command["body"]["currentDevice"]["deviceId"])
        types = (0, 4) if event == 5 else (0,)
        if event == 5 and self.file_receiver_factory is not None:
            types += (7,)
        if event == 5 and self.sound_sender_factory is not None:
            types += (13,)
        body = self.control.client.issue(owner, types,
                                         authorized=True, license="noLicense")
        self.request_pending = True
        self.events["session_granted"] += 1
        return body

    def _control_message(self, message, now):
        if message.kind == PEER_CONNECT_REQUEST and self.request_pending and self.ready:
            result = self.control.client.result
            public = IPv4Route(result.public_address, result.public_port)
            local = IPv4Route(ipaddress.IPv4Address(self.control.listen_address), self.control.local_port)
            reply = self.direct.offer(PeerConnectOffer.decode(message), public=public, local=local, now=now)
            if reply is not None:
                self.control.client.send(reply.encode())
                self.events["direct_route_offer"] += 1
        elif message.kind == FORWARD_SERVER_HINT and self.request_pending:
            self._offer_relay(ForwardServerHint.decode(message))

    def _offer_relay(self, hint):
        relay_request(hint)
        if hint.route_name in self.relays:
            return
        self.events["forward_route_offer"] += 1
        # Match the certificate name and port to a cloud-offered TLS server.
        endpoint = next((item for item in self.endpoints if item.transport == "tls"
                         and item.address().partition("://")[2].lower().encode("ascii") == hint.primary.lower()), None)
        if endpoint is None or not hint.tls or len(self.relays) >= 4 or not self.direct.authorized:
            self.control.client.send(hint.reply(connected=False).encode())
            self.events["forward_route_refused"] += 1
            return
        relay = SdkRelayPeer(hint, endpoint, self.control.client.registry, self.capture_factory,
                             clock=self.clock, events=self.events, data_reply=self._data_reply,
                             file_receiver_factory=self.file_receiver_factory,
                             sound_sender_factory=self.sound_sender_factory)
        self.relays[hint.route_name] = relay
        # The control reply acknowledges scheduling the relay connector. The
        # connector receives the PHSRC response asynchronously.
        self.control.client.send(hint.reply(connected=True).encode())
        self.events["forward_route_accepted"] += 1

    def _join_relay(self, route_name, send):
        # The TLS path must already have validated the cloud-issued desktop
        # name. A direct offer and a matching MP route only attach a path.
        channels = [channel for relay in self.relays.values() for channel in relay.channels.values()
                    if channel.route_name is not None and not channel.desktop.closed
                    and channel.desktop.binding is not None and not channel.desktop.binding.revoked
                    and compare_digest(channel.route_name, route_name)]
        if len(channels) == 1 and channels[0].desktop.attach_direct(send):
            return channels[0].desktop
        self.events["direct_route_join_unmatched"] += 1
        return None

    def _pump_relays(self):
        for name, relay in tuple(self.relays.items()):
            was_connected = relay.connected
            try:
                relay.tick()
            except ConnectionResetError:
                relay.failure = "peer_reset" if relay.channel_opened else "preconnection_reset"
                relay.close()
            except (OSError, ProtocolError) as error:
                if not relay.failure:
                    relay.failure = "relay_protocol" if isinstance(error, ProtocolError) else "relay_io"
                relay.close()
            if not was_connected and relay.connected:
                self.events["forward_transport_connected"] += 1
            if relay.closed:
                if relay.failure:
                    self.events["forward_failure_" + relay.failure] += 1
                self.events["forward_peer_ended" if relay.channel_opened else "forward_route_failed"] += 1
                del self.relays[name]

    def pump(self):
        if self.sock is None:
            return
        now = int(self.clock() * 1000)
        sound_running = self.sound_sender is not None and self.sound_sender.running
        sound_packets = self.sound_sender.sequence if self.sound_sender is not None else 0
        control_was_open = not self.control.closed
        for _ in range(128):
            try:
                data, source = self.sock.recvfrom(MAX_DATAGRAM)
            except BlockingIOError:
                break
            if source == self.control.peer:
                try:
                    for message in self.control.feed(data, source, now):
                        self._control_message(message, now)
                except ProtocolError:
                    if self.control.closed:
                        raise
            elif self.request_pending:
                if data.startswith(b"oray"):
                    try:
                        self.direct.feed(data, source, now)
                    except ProtocolError:
                        pass
                elif data.startswith(b"rtun"):
                    self.direct.observe_probe(data, source, now)
        if self.control.closed:
            if control_was_open:
                self.events["sdk_control_" + (self.control.failure or "closed")] += 1
            if self.control.failure != "peer_closed":
                raise ProtocolError("SDK UDP control disconnected")
            if not self.active:
                self.events["sdk_control_reregister"] += 1
                self.stop()
                return
        else:
            self.control.tick(now)
        self.direct.tick(now)
        self._pump_relays()
        if self.sound_sender is not None:
            if self.sound_sender.running != sound_running:
                self.events["sound_started" if self.sound_sender.running else "sound_stopped"] += 1
            if sound_packets == 0 and self.sound_sender.sequence > 0:
                self.events["sound_first_rtp"] += 1
        if self.request_pending and not self.direct.authorized:
            if not self.active and not any(binding.revoked for binding in self.control.client.registry.bindings):
                self.events["session_open_timeout"] += 1
            self.stop()

    def stop(self):
        self.request_pending = False
        try:
            if self.control is not None:
                self.control.client.stop_businesses()
        finally:
            if self.direct is not None:
                self.direct.close()
            for relay in self.relays.values():
                relay.close(notify=True)
            self.relays.clear()
            self.sound_sender = None

    def close(self):
        try:
            self.stop()
        finally:
            try:
                if self.control is not None:
                    self.control.close()
            finally:
                if self.sock is not None:
                    self.sock.close()
                self.sock = self.control = self.direct = None
