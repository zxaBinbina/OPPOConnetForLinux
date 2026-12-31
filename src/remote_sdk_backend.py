"""Socket and session ownership for the Linux SDK receiver."""
import errno
import ipaddress
import socket
import time
from collections import Counter

from remote_protocol import MAX_DATAGRAM, ProtocolError
from remote_sdk_direct import SdkDirectPeers
from remote_sdk_endpoints import parse_sdk_endpoints
from remote_sdk_protocol import ClientBootstrap, FORWARD_SERVER_HINT, PEER_CONNECT_REQUEST
from remote_sdk_relay import SdkRelayPeer, relay_request
from remote_sdk_routes import ForwardServerHint, IPv4Route, PeerConnectOffer
from remote_sdk_udp import SdkUdpControl
from remote_session import ProtocolGap


class SdkReceiverBackend:
    def __init__(self, capture_factory, *, clock=time.monotonic):
        self.capture_factory, self.clock = capture_factory, clock
        self.sock = self.control = self.direct = None
        self.request_pending = False
        self.relays = {}
        self.endpoints = ()
        self.events = Counter()

    @property
    def ready(self):
        client = self.control.client if self.control is not None else None
        return bool(client and client.registered and client.result.route_number
                    and client.result.public_port and not client.result.public_address.is_unspecified)

    @property
    def active(self):
        return bool((self.direct and self.direct.active) or any(relay.active for relay in self.relays.values()))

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
            self.control = SdkUdpControl(self.sock, peer, listen_address=local_address)
            self.control.start(registration, int(self.clock() * 1000))
            self.direct = SdkDirectPeers(self.sock, self.control.client.registry, self.capture_factory,
                                         clock=self.clock, events=self.events)
        except Exception:
            self.close()
            raise

    def start(self, registration, command, event):
        if not self.ready or event not in (1, 5):
            raise ProtocolGap("desktop SDK session unavailable")
        owner = str(command["body"]["currentDevice"]["deviceId"])
        body = self.control.client.issue(owner, (0,), authorized=True, license="noLicense")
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
        relay = SdkRelayPeer(hint, endpoint, self.control.client.registry, self.capture_factory, clock=self.clock)
        self.relays[hint.route_name] = relay
        # The control reply acknowledges scheduling the relay connector. The
        # connector receives the PHSRC response asynchronously.
        self.control.client.send(hint.reply(connected=True).encode())
        self.events["forward_route_accepted"] += 1

    def _pump_relays(self):
        for name, relay in tuple(self.relays.items()):
            was_connected = relay.connected
            opening_controls = relay.desktop.opening_controls.copy() if relay.desktop else Counter()
            try:
                had_channel = relay.channel is not None
                had_binding = relay.desktop is not None and relay.desktop.binding is not None
                had_peer_request = relay.peer_request_received
                relay.tick()
                if not had_channel and relay.channel is not None:
                    self.events["forward_route_established"] += 1
                if not had_peer_request and relay.peer_request_received:
                    self.events["forward_peer_request"] += 1
                if not had_binding and relay.desktop is not None and relay.desktop.binding is not None:
                    self.events["forward_desktop_bound"] += 1
            except ConnectionResetError:
                relay.failure = "peer_reset" if relay.channel else "preconnection_reset"
                relay.close()
            except (OSError, ProtocolError) as error:
                if not relay.failure:
                    failure = relay.desktop.opening_failure if relay.desktop else ""
                    relay.failure = failure or ("peer_protocol" if isinstance(error, ProtocolError) else "peer_io")
                relay.close()
            if relay.desktop:
                for control, count in (relay.desktop.opening_controls - opening_controls).items():
                    self.events["forward_opening_" + control] += count
            if not was_connected and relay.connected:
                self.events["forward_transport_connected"] += 1
            if relay.closed:
                if relay.failure:
                    self.events["forward_failure_" + relay.failure] += 1
                self.events["forward_peer_ended" if relay.channel else "forward_route_failed"] += 1
                del self.relays[name]

    def pump(self):
        if self.sock is None:
            return
        now = int(self.clock() * 1000)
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
            raise ProtocolError("SDK UDP control disconnected")
        self.control.tick(now)
        self.direct.tick(now)
        self._pump_relays()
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
                relay.close()
            self.relays.clear()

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
