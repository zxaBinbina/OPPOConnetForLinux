"""Socket and session ownership for the Linux SDK receiver."""
import errno
import ipaddress
import socket
import time

from remote_protocol import MAX_DATAGRAM, ProtocolError
from remote_sdk_direct import SdkDirectPeers
from remote_sdk_endpoints import parse_sdk_endpoints
from remote_sdk_protocol import ClientBootstrap, FORWARD_SERVER_HINT, PEER_CONNECT_REQUEST
from remote_sdk_routes import ForwardServerHint, IPv4Route, PeerConnectOffer
from remote_sdk_udp import SdkUdpControl
from remote_session import ProtocolGap


class SdkReceiverBackend:
    def __init__(self, capture_factory, *, clock=time.monotonic):
        self.capture_factory, self.clock = capture_factory, clock
        self.sock = self.control = self.direct = None
        self.request_pending = False

    @property
    def ready(self):
        client = self.control.client if self.control is not None else None
        return bool(client and client.registered and client.result.route_number
                    and client.result.public_port and not client.result.public_address.is_unspecified)

    @property
    def active(self):
        return bool(self.direct and self.direct.active)

    def open(self, registration):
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
                    local_address = route.getsockname()[0]
            except OSError:
                continue
            return self.open_socket(registration, peer, local_address)
        raise ProtocolGap("no IPv4 SDK UDP control route available")

    def open_socket(self, registration, peer, local_address):
        if self.sock is not None:
            raise ProtocolError("SDK receiver is already open")
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            try:
                self.sock.bind((local_address, 15152))
            except OSError as error:
                if error.errno != errno.EADDRINUSE:
                    raise
                self.sock.bind((local_address, 0))
            self.sock.setblocking(False)
            self.control = SdkUdpControl(self.sock, peer, listen_address=local_address)
            self.control.start(registration, int(self.clock() * 1000))
            self.direct = SdkDirectPeers(self.sock, self.control.client.registry, self.capture_factory, clock=self.clock)
        except Exception:
            self.close()
            raise

    def start(self, registration, command, event):
        if not self.ready or event not in (1, 5):
            raise ProtocolGap("desktop SDK session unavailable")
        owner = str(command["body"]["currentDevice"]["deviceId"])
        body = self.control.client.issue(owner, (0,), authorized=True, license="noLicense")
        self.request_pending = True
        return body

    def _control_message(self, message, now):
        if message.kind == PEER_CONNECT_REQUEST and self.request_pending and self.ready:
            result = self.control.client.result
            public = IPv4Route(result.public_address, result.public_port)
            local = IPv4Route(ipaddress.IPv4Address(self.control.listen_address), self.control.local_port)
            reply = self.direct.offer(PeerConnectOffer.decode(message), public=public, local=local, now=now)
            if reply is not None:
                self.control.client.send(reply.encode())
        elif message.kind == FORWARD_SERVER_HINT and self.request_pending:
            accepted = ForwardServerHint.decode(message)
            self.control.client.send(accepted.reply(connected=False).encode())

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
            elif self.request_pending and data.startswith(b"oray"):
                try:
                    self.direct.feed(data, source, now)
                except ProtocolError:
                    pass
        if self.control.closed:
            raise ProtocolError("SDK UDP control disconnected")
        self.control.tick(now)
        self.direct.tick(now)
        if self.request_pending and not self.direct.authorized:
            self.stop()

    def stop(self):
        self.request_pending = False
        try:
            if self.control is not None:
                self.control.client.stop_businesses()
        finally:
            if self.direct is not None:
                self.direct.close()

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
