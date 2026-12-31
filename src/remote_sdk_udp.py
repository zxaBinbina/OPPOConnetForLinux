"""Main-server registration on a caller-owned Oray UDP socket."""
import ipaddress

from remote_oray_handshake import OrayHandshake
from remote_oray_stream import OrayLegacyChannel
from remote_protocol import OrayPacket, ProtocolError
from remote_sdk_client import SdkClientRegistration
from remote_sdk_endpoints import parse_sdk_endpoints
from remote_sdk_protocol import ClientBootstrap


class SdkUdpControl:
    """A single control route identified by its resolved IPv4 endpoint.

    The socket owner routes datagrams and calls tick with a monotonic
    millisecond clock. It can share the local UDP port with other peer routes.
    """

    def __init__(self, sock, peer, *, listen_address, close_transport=lambda: None,
                 keep_bound_on_peer_close=lambda: False):
        if not isinstance(peer, tuple) or len(peer) != 2 or not isinstance(peer[0], str):
            raise ProtocolError("resolved SDK IPv4 endpoint required")
        try:
            address = str(ipaddress.IPv4Address(peer[0]))
        except ValueError:
            raise ProtocolError("resolved SDK IPv4 endpoint required") from None
        self.sock, self.peer = sock, (address, peer[1])
        self.listen_address = listen_address
        self.local_port = sock.getsockname()[1]
        self.handshake = OrayHandshake(self.local_port, peer[1], initiator=True)
        self.channel = self.registration = None
        self.client = SdkClientRegistration(self._send_sdk, close_transport=self.close)
        self.close_transport = close_transport
        self.keep_bound_on_peer_close = keep_bound_on_peer_close
        self.attempts, self.deadline = 0, 0
        self.last_received = self.next_probe = None
        self.closed = False
        self.failure = ""

    def start(self, registration, now):
        if self.closed or self.registration is not None or self.channel is not None:
            raise ProtocolError("SDK UDP control connection already started or closed")
        bootstrap = ClientBootstrap.from_registration(registration)
        if not any(endpoint.transport == "udp" and endpoint.port == self.peer[1]
                   for endpoint in parse_sdk_endpoints(bootstrap.addresses)):
            raise ProtocolError("SDK UDP endpoint was not offered by cloud registration")
        self.registration = registration
        try:
            self._send_handshake(self.handshake.start(), now)
        except Exception:
            self.close()
            raise

    def _send_handshake(self, wire, now):
        self._write(wire)
        self.attempts += 1
        self.deadline = now + 500

    def _write(self, wire):
        try:
            self.sock.sendto(wire, self.peer)
        except OSError:
            self.failure = "socket_write"
            self.close()
            raise

    def _send_sdk(self, data):
        self.channel.send(data)

    def tick(self, now):
        if self.closed or (self.registration is None and self.channel is None):
            return
        try:
            if self.channel is not None:
                self.client.check()
                if now - self.last_received >= 30000:
                    self.failure = "peer_timeout"
                    raise ProtocolError("SDK UDP control peer timed out")
                if now >= self.next_probe:
                    self._write(self.channel.control(7))
                    self.next_probe = now + 5000
                for wire in self.channel.flush(now):
                    self._write(wire)
            elif now >= self.deadline:
                if self.attempts >= 6:
                    self.failure = "handshake_timeout"
                    raise ProtocolError("SDK UDP control handshake timed out")
                self._send_handshake(self.handshake.retry(), now)
        except Exception:
            if not self.failure:
                self.failure = "registration" if not self.client.registered else "reliable_delivery"
            self.close()
            raise

    def feed(self, data, source, now):
        if self.closed or source != self.peer or (self.registration is None and self.channel is None):
            return []
        packet = OrayPacket.decode(data)
        if packet.kind == 0xFB:
            wire = self.handshake.feed(data)
            self._write(wire)
            if self.channel is None:
                try:
                    channel = self.handshake.channel()
                    if not isinstance(channel, OrayLegacyChannel):
                        raise ProtocolError("unsupported SDK UDP control channel")
                    self.channel = channel
                    self.last_received, self.next_probe = now, now + 5000
                    self.client.start(self.registration, established=True, listen_address=self.listen_address,
                                      listen_port=self.local_port)
                    self.registration = None
                    self.tick(now)
                except Exception:
                    self.close()
                    raise
            return []
        if self.channel is None:
            return []
        if (packet.source == self.peer[1] and packet.destination == self.local_port and packet.mode == 2
                and packet.kind in (5, 7, 0xF8, 0xFA) and not packet.body):
            if packet.kind in (5, 0xFA):
                self.failure = "peer_closed"
                if packet.kind == 5:
                    self._write(self.channel.control(0xFA))
                self.close(keep_bound=self.keep_bound_on_peer_close())
                return []
            self.last_received = now
            if packet.kind == 7:
                self._write(self.channel.control(0xF8))
            return []
        payload, ack = self.channel.feed(data)
        self.last_received = now
        if ack is not None:
            self._write(ack)
        return self.client.feed(payload) if payload is not None else []

    def close(self, *, keep_bound=False):
        if self.closed:
            return
        self.closed = True
        self.registration = None
        try:
            self.client.close(keep_bound=keep_bound)
        finally:
            self.handshake.close()
            if self.channel is not None:
                self.channel.close()
                self.channel = None
            self.close_transport()
