"""Reliable payloads on already negotiated Oray connections."""
from collections import deque

from remote_protocol import MAX_DATAGRAM, MAX_MESSAGE, KcpStream, OrayPacket, ProtocolError

UINT32_MAX = 0xFFFFFFFF


class OrayKcpChannel:
    """Wrap established directional crypto contexts and the connection's IDs.

    The datagram owner checks the UDP source address and handles the Oray
    handshake and disconnect. This class multiplexes no unauthenticated peers.
    """

    def __init__(self, local_id, remote_id, *, encrypt, decrypt, mtu=1358, window=128, flags=0, generation=0):
        if (any(type(value) is not int or not 1 <= value <= 0xFFFF for value in (local_id, remote_id))
                or any(type(value) is not int or not 0 <= value <= 255 for value in (flags, generation))):
            raise ProtocolError("invalid Oray KCP connection parameters")
        self.local_id, self.remote_id = local_id, remote_id
        self.encrypt, self.decrypt = encrypt, decrypt
        self.flags, self.generation = flags, generation
        self.stream = KcpStream(mtu=mtu, window=window, stream_mode=True)

    def send(self, data):
        self.stream.send(data)

    def receive(self):
        return self.stream.receive()

    def packet(self, kind, *, sequence=0):
        return OrayPacket(kind, self.local_id, self.remote_id, sequence=sequence, flags=self.flags,
                          generation=self.generation).encode()

    def inspect(self, data):
        packet = OrayPacket.decode(data)
        if (packet.mode != 2 or packet.extension_length or packet.source != self.remote_id
                or packet.destination != self.local_id):
            raise ProtocolError("unexpected Oray packet for this connection")
        return packet

    def flush(self, now):
        return [OrayPacket(0x0D, self.local_id, self.remote_id, self.encrypt(packet),
                           sequence=1, flags=self.flags, generation=self.generation).encode()
                for packet in self.stream.flush(now)]

    def feed(self, data, now):
        packet = self.inspect(data)
        if packet.kind != 0x0D or not packet.body:
            raise ProtocolError("unexpected Oray KCP packet for this connection")
        self.stream.input(self.decrypt(packet.content), now)


class OrayLegacyChannel:
    """The observed 01/FE stop-and-wait profile used by the control connection.

    The connection owner supplies the initial sequence and the local flags
    from the handshake, then calls flush on its monotonic millisecond clock.
    """

    def __init__(self, local_id, remote_id, *, encrypt, decrypt, send_sequence, receive_sequence,
                 flags=0, generation=0, retry_ms=300, max_attempts=8):
        if (any(type(value) is not int or not 1 <= value <= 0xFFFF for value in (local_id, remote_id))
                or any(type(value) is not int or not 0 <= value <= UINT32_MAX
                       for value in (send_sequence, receive_sequence))
                or any(type(value) is not int or not 0 <= value <= 255 for value in (flags, generation))
                or type(retry_ms) is not int or not 10 <= retry_ms <= 5000
                or type(max_attempts) is not int or not 1 <= max_attempts <= 20):
            raise ProtocolError("invalid legacy Oray channel parameters")
        self.local_id, self.remote_id = local_id, remote_id
        self.send_sequence, self.receive_sequence = send_sequence, receive_sequence
        self.flags, self.generation = flags, generation
        self.encrypt, self.decrypt = encrypt, decrypt
        self.retry_ms, self.max_attempts = retry_ms, max_attempts
        self.queue = deque()
        self.pending_bytes = 0
        self.attempts, self.deadline = 0, 0
        self.have_received = self.closed = False

    def _encode(self, kind, sequence, body=b""):
        return OrayPacket(kind, self.local_id, self.remote_id, body, sequence,
                          flags=self.flags, generation=self.generation).encode()

    def control(self, kind):
        return self._encode(kind, 0)

    def send(self, data):
        if self.closed or not isinstance(data, bytes) or not 1 <= len(data) <= MAX_DATAGRAM - 42:
            raise ProtocolError("invalid legacy Oray send payload")
        if len(self.queue) >= 128 or self.pending_bytes + len(data) > MAX_MESSAGE:
            raise ProtocolError("legacy Oray send queue full")
        self.queue.append(data)
        self.pending_bytes += len(data)

    def flush(self, now):
        if self.closed or not self.queue or now < self.deadline:
            return []
        if self.attempts == self.max_attempts:
            self.close()
            raise ProtocolError("legacy Oray acknowledgement timed out")
        wire = self._encode(1, self.send_sequence, self.encrypt(self.queue[0]))
        self.attempts += 1
        self.deadline = now + self.retry_ms
        return [wire]

    def feed(self, data):
        """Return the delivered payload and the acknowledgement, if any."""
        packet = OrayPacket.decode(data)
        if (self.closed or packet.mode != 2 or packet.extension_length
                or packet.source != self.remote_id or packet.destination != self.local_id):
            raise ProtocolError("unexpected legacy Oray packet for this connection")
        if packet.kind == 0xFE and not packet.body:
            if self.attempts and packet.sequence == (self.send_sequence + 1) & UINT32_MAX:
                self.send_sequence = packet.sequence
                self.pending_bytes -= len(self.queue.popleft())
                self.attempts = self.deadline = 0
            return None, None
        if packet.kind != 1 or not packet.body:
            raise ProtocolError("unsupported legacy Oray data packet")
        if packet.sequence != self.receive_sequence:
            if self.have_received and packet.sequence == (self.receive_sequence - 1) & UINT32_MAX:
                return None, self._encode(0xFE, self.receive_sequence)
            return None, None
        payload = self.decrypt(packet.body)
        self.have_received = True
        self.receive_sequence = (self.receive_sequence + 1) & UINT32_MAX
        return payload, self._encode(0xFE, self.receive_sequence)

    def close(self):
        self.closed = True
        self.queue.clear()
        self.pending_bytes = 0
        self.attempts = self.deadline = 0
