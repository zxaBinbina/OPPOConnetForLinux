"""Desktop connections admitted by a direct-route offer on the SDK control socket."""
from dataclasses import dataclass
from collections import Counter, deque
import errno
from secrets import token_hex
import time

from remote_oray_handshake import OrayHandshake
from remote_protocol import KcpTimeout, OrayPacket, ProtocolError
from remote_sdk_host import SdkDesktopHost
from remote_sdk_protocol import SdkPeerStream, peer_opening

RTUN_PREFIX = b"rtunoray.remote.p2p\0"
UDP_SEND_BURST = 32


@dataclass
class DirectOffer:
    destinations: tuple
    probe: bytes
    interval: int
    due: int
    expires: int


class DirectPeer:
    def __init__(self, sock, endpoint, registry, capture_factory, now, clock, join_relay, data_reply=None,
                 file_receiver_factory=None, sound_sender_factory=None):
        self.sock, self.endpoint = sock, endpoint
        self.registry, self.capture_factory, self.clock = registry, capture_factory, clock
        self.handshake = OrayHandshake(sock.getsockname()[1], endpoint[1], initiator=False, enable_chacha=True)
        self.channel = self.desktop = None
        self.join_relay = join_relay
        self.data_reply = data_reply
        self.file_receiver_factory = file_receiver_factory
        self.sound_sender_factory = sound_sender_factory
        self.shared = False
        self.peer_stream = SdkPeerStream()
        self.send_reliable = None
        self.outgoing = deque()
        self.last_received, self.next_probe, self.retry_at = now, now + 5000, now + 500
        self.closed = False
        self.end_reason = ""

    def write(self, wire):
        if len(self.outgoing) < UDP_SEND_BURST:
            self.outgoing.append(wire)

    def _drain(self):
        for _ in range(UDP_SEND_BURST):
            if not self.outgoing:
                return
            try:
                self.sock.sendto(self.outgoing[0], self.endpoint)
            except OSError as error:
                if error.errno not in (errno.EAGAIN, errno.ENOBUFS):
                    raise
                return
            self.outgoing.popleft()

    def _feed_reliable(self, chunk):
        for envelope in self.peer_stream.feed(chunk):
            if not self.shared and self.desktop.binding is None:
                opening = peer_opening(envelope)
                if opening is not None and opening.header_flags[-1] & 1:
                    relay_host = self.join_relay(opening.body, self.send_reliable)
                    if relay_host is not None:
                        self.desktop.close()
                        self.desktop, self.shared = relay_host, True
                        continue
            self.desktop.feed_packet(envelope, reply=self.send_reliable)

    def feed(self, data, now):
        packet = OrayPacket.decode(data)
        if self.channel is None:
            if packet.kind not in (4, 6):
                return
            reply = self.handshake.feed(data)
            if reply is not None:
                self.write(reply)
            elif self.handshake.desktop_transport:
                self.channel = self.handshake.channel()
                self.send_reliable = self.channel.send
                self.desktop = SdkDesktopHost(self.registry, token_hex(16), self.capture_factory(), self.send_reliable,
                                              established=True, clock=self.clock, allow_route_opening=True,
                                              data_reply=self.data_reply, file_receiver_factory=self.file_receiver_factory,
                                              sound_sender_factory=self.sound_sender_factory)
            else:
                self.close()
            self.last_received = now
            return

        packet = self.channel.inspect(data)
        if packet.kind == 0x0D:
            self.channel.feed(data, now)
            self.last_received = now
            while (chunk := self.channel.receive()) is not None:
                try:
                    self._feed_reliable(chunk)
                except ProtocolError:
                    if not self.desktop.opening_failure:
                        self.desktop.opening_failure = "peer_stream_format"
                    self.close(notify=True)
                    raise
        elif packet.kind == 0 and packet.body and self.desktop.active:
            payload = self.channel.decrypt(packet.body)
            self.desktop.feed_unreliable(payload)
            self.last_received = now
        elif not packet.body and packet.kind in (5, 7, 0xF8, 0xFA):
            self.last_received = now
            if packet.kind == 7:
                self.write(self.channel.packet(0xF8))
            elif packet.kind in (5, 0xFA):
                self.end_reason = "peer_disconnect"
                self.close(reply=packet.kind == 5)

    def tick(self, now):
        if self.channel is None:
            if now - self.last_received >= 5000:
                self.end_reason = "handshake_timeout"
                self.close()
            elif now >= self.retry_at:
                if (wire := self.handshake.retry()) is not None:
                    if not self.outgoing:
                        self.write(wire)
                self.retry_at = now + 500
            self._drain()
            return
        if now - self.last_received >= 20000:
            self.end_reason = "idle_timeout"
            self.close()
            return
        if now >= self.next_probe:
            self.write(self.channel.packet(7))
            self.next_probe = now + 5000
        if self.desktop.closed:
            self.close(notify=True)
            return
        if not self.shared or self.desktop.relay_send is None:
            self.desktop.pump(0)
        if not self.outgoing:
            self.outgoing.extend(self.channel.flush(now))
        self._drain()

    def close(self, *, notify=False, reply=False):
        if self.closed:
            return
        self.closed = True
        try:
            if (notify or reply) and self.channel is not None:
                self.sock.sendto(self.channel.packet(0xFA if reply else 5), self.endpoint)
        except OSError:
            pass
        finally:
            self.handshake.close()
            if self.desktop is not None:
                if self.shared:
                    self.desktop.detach_direct()
                else:
                    self.desktop.close()
            self.channel = None
            self.outgoing.clear()


class SdkDirectPeers:
    """Bounded candidate set for one cloud request."""

    def __init__(self, sock, registry, capture_factory, *, clock=time.monotonic, events=None, join_relay=None,
                 data_reply=None, file_receiver_factory=None, sound_sender_factory=None):
        self.sock, self.registry, self.capture_factory, self.clock = sock, registry, capture_factory, clock
        self.offers, self.peers = {}, {}
        self.events = events if events is not None else Counter()
        self.join_relay = join_relay or (lambda name, send: None)
        self.data_reply = data_reply
        self.file_receiver_factory = file_receiver_factory
        self.sound_sender_factory = sound_sender_factory

    @property
    def authorized(self):
        # A file-only grant has no desktop business. If a desktop was
        # issued, its end still revokes the dependent auxiliary channels.
        primary = 0 if any(b.session_type == 0 for b in self.registry.bindings) else 7
        return any(binding.session_type == primary and not binding.revoked
                   and (binding.connection is not None or self.clock() < binding.deadline)
                   for binding in self.registry.bindings)

    @property
    def active(self):
        return any(peer.desktop is not None and peer.desktop.active for peer in self.peers.values())

    def offer(self, offer, *, public, local, now):
        if not self.authorized or len(self.offers) >= 8:
            return None
        destinations = tuple(dict.fromkeys((str(route.address), route.port) for route in (offer.local, offer.public)))
        probe = offer.probe(public=public, local=local)
        candidate = DirectOffer(destinations, probe, max(20, min(1000, offer.probe_interval)), now, now + 5000)
        self.offers.setdefault(offer.correlation, candidate)
        return offer.reply(public=public, local=local)

    def feed(self, data, source, now):
        if not self.authorized:
            return
        peer = self.peers.get(source)
        if peer is None:
            if len(self.peers) >= 8 or not self._offered_source(source, now):
                self.events["direct_unmatched_source"] += 1
                return
            packet = OrayPacket.decode(data)
            if packet.kind != 4:
                return
            peer = DirectPeer(self.sock, source, self.registry, self.capture_factory, now, self.clock,
                              self.join_relay, self.data_reply, self.file_receiver_factory, self.sound_sender_factory)
            self.peers[source] = peer
            self.events["direct_peer_handshake"] += 1
        try:
            had_desktop = peer.desktop is not None
            had_binding = had_desktop and peer.desktop.binding is not None
            was_shared = peer.shared
            opening_controls = peer.desktop.opening_controls.copy() if had_desktop else Counter()
            peer.feed(data, now)
            if not had_desktop and peer.desktop is not None:
                self.events["direct_peer_connected"] += 1
            if not had_binding and peer.desktop is not None and peer.desktop.binding is not None and not peer.shared:
                business = 'data' if peer.desktop.data_bound else peer.desktop.binding.plugin
                self.events['direct_' + business + '_bound'] += 1
            if had_desktop and peer.shared and not had_binding:
                self.events["direct_route_joined"] += 1
        except (OSError, ProtocolError):
            if peer.closed or peer.desktop is None or peer.desktop.closed:
                if peer.desktop is not None and peer.desktop.opening_failure:
                    self.events["direct_failure_" + peer.desktop.opening_failure] += 1
                peer.close()
                self.events["direct_peer_rejected"] += 1
        if peer.desktop is not None:
            if peer.shared == was_shared:
                for control, count in (peer.desktop.opening_controls - opening_controls).items():
                    self.events["direct_opening_" + control] += count
        if peer.closed:
            if peer.end_reason:
                self.events["direct_ended_" + peer.end_reason] += 1
            self.peers.pop(source, None)

    def _offered_source(self, source, now):
        return any(now < offer.expires and source in offer.destinations for offer in self.offers.values())

    def observe_probe(self, data, source, now):
        if len(data) == 116 and data.startswith(RTUN_PREFIX) and self._offered_source(source, now):
            self.events["direct_probe_received"] += 1

    def tick(self, now):
        for key, offer in tuple(self.offers.items()):
            if now >= offer.expires:
                del self.offers[key]
            elif now >= offer.due:
                for destination in offer.destinations:
                    try:
                        self.sock.sendto(offer.probe, destination)
                    except OSError as error:
                        if error.errno not in (errno.EAGAIN, errno.ENOBUFS):
                            raise
                offer.due = now + offer.interval
        for source, peer in tuple(self.peers.items()):
            try:
                peer.tick(now)
            except (OSError, ProtocolError) as error:
                if isinstance(error, KcpTimeout):
                    reason = "kcp_timeout"
                elif isinstance(error, OSError):
                    reason = "socket_" + (str(error.errno) if error.errno is not None else "io")
                else:
                    reason = peer.desktop.opening_failure if peer.desktop is not None else ""
                    reason = reason or "peer_pump"
                self.events["direct_failure_" + reason] += 1
                peer.close(notify=True)
                self.events["direct_peer_ended"] += 1
            if peer.closed:
                if peer.end_reason:
                    self.events["direct_ended_" + peer.end_reason] += 1
                del self.peers[source]

    def close(self):
        for peer in self.peers.values():
            peer.close(notify=True)
        self.peers.clear()
        self.offers.clear()
