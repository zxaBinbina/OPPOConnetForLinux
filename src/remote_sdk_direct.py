"""Desktop connections admitted by a direct-route offer on the SDK control socket."""
from dataclasses import dataclass
from collections import Counter
from secrets import token_hex
import time

from remote_oray_handshake import OrayHandshake
from remote_protocol import OrayPacket, ProtocolError
from remote_sdk_host import SdkDesktopHost

RTUN_PREFIX = b"rtunoray.remote.p2p\0"


@dataclass
class DirectOffer:
    destinations: tuple
    probe: bytes
    interval: int
    due: int
    expires: int


class DirectPeer:
    def __init__(self, sock, endpoint, registry, capture_factory, now, clock):
        self.sock, self.endpoint = sock, endpoint
        self.registry, self.capture_factory, self.clock = registry, capture_factory, clock
        self.handshake = OrayHandshake(sock.getsockname()[1], endpoint[1], initiator=False, enable_chacha=True)
        self.channel = self.desktop = None
        self.last_received, self.next_probe, self.retry_at = now, now + 5000, now + 500
        self.closed = False

    def write(self, wire):
        self.sock.sendto(wire, self.endpoint)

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
                self.desktop = SdkDesktopHost(self.registry, token_hex(16), self.capture_factory(), self.channel.send,
                                              established=True, clock=self.clock, allow_route_opening=True)
            else:
                self.close()
            self.last_received = now
            return

        packet = self.channel.inspect(data)
        if packet.kind == 0x0D:
            self.channel.feed(data, now)
            self.last_received = now
            while (chunk := self.channel.receive()) is not None:
                self.desktop.feed_reliable(chunk)
        elif packet.kind == 0 and packet.body and self.desktop.active:
            payload = self.channel.decrypt(packet.body)
            self.desktop.feed_unreliable(payload)
            self.last_received = now
        elif not packet.body and packet.kind in (5, 7, 0xF8, 0xFA):
            if packet.kind == 7:
                self.write(self.channel.packet(0xF8))
            elif packet.kind in (5, 0xFA):
                if packet.kind == 5:
                    self.write(self.channel.packet(0xFA))
                self.close()

    def tick(self, now):
        if self.channel is None:
            if now - self.last_received >= 5000:
                self.close()
            elif now >= self.retry_at:
                if (wire := self.handshake.retry()) is not None:
                    self.write(wire)
                self.retry_at = now + 500
            return
        if now - self.last_received >= 20000:
            self.close()
            return
        if now >= self.next_probe:
            self.write(self.channel.packet(7))
            self.next_probe = now + 5000
        self.desktop.pump(0)
        for wire in self.channel.flush(now):
            self.write(wire)

    def close(self, *, notify=False):
        if self.closed:
            return
        self.closed = True
        try:
            if notify and self.channel is not None:
                self.write(self.channel.packet(5))
        except OSError:
            pass
        finally:
            self.handshake.close()
            if self.desktop is not None:
                self.desktop.close()
            self.channel = None


class SdkDirectPeers:
    """Bounded candidate set for one cloud request."""

    def __init__(self, sock, registry, capture_factory, *, clock=time.monotonic, events=None):
        self.sock, self.registry, self.capture_factory, self.clock = sock, registry, capture_factory, clock
        self.offers, self.peers = {}, {}
        self.events = events if events is not None else Counter()

    @property
    def authorized(self):
        return any(binding.session_type == 0 and not binding.revoked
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
            peer = DirectPeer(self.sock, source, self.registry, self.capture_factory, now, self.clock)
            self.peers[source] = peer
            self.events["direct_peer_handshake"] += 1
        try:
            had_desktop = peer.desktop is not None
            had_binding = had_desktop and peer.desktop.binding is not None
            opening_controls = peer.desktop.opening_controls.copy() if had_desktop else Counter()
            peer.feed(data, now)
            if not had_desktop and peer.desktop is not None:
                self.events["direct_peer_connected"] += 1
            if not had_binding and peer.desktop is not None and peer.desktop.binding is not None:
                self.events["direct_desktop_bound"] += 1
        except (OSError, ProtocolError):
            if peer.desktop is None or peer.desktop.closed:
                if peer.desktop is not None and peer.desktop.opening_failure:
                    self.events["direct_failure_" + peer.desktop.opening_failure] += 1
                peer.close()
                self.events["direct_peer_rejected"] += 1
        if peer.desktop is not None:
            for control, count in (peer.desktop.opening_controls - opening_controls).items():
                self.events["direct_opening_" + control] += count
        if peer.closed:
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
                    self.sock.sendto(offer.probe, destination)
                offer.due = now + offer.interval
        for source, peer in tuple(self.peers.items()):
            try:
                peer.tick(now)
            except (OSError, ProtocolError):
                peer.close(notify=True)
                self.events["direct_peer_ended"] += 1
            if peer.closed:
                del self.peers[source]

    def close(self):
        for peer in self.peers.values():
            peer.close(notify=True)
        self.peers.clear()
        self.offers.clear()
