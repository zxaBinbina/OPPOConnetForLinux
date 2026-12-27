"""Recovered MPStream receive ordering within a separately authenticated stream.

The network owner supplies the receive counter established during connection.
Announcements, acknowledgements and keepalives cannot authenticate that owner.
Channel selection, retransmission and migration remain the network owner's job.
"""
import struct

from remote_protocol import MAX_MESSAGE, ProtocolError
from remote_sdk_protocol import SdkPeerHello


class SdkPeerReceiver:
    def __init__(self, send_control, *, receive_sequence=0, max_pending=128, max_pending_bytes=MAX_MESSAGE):
        if (type(receive_sequence) is not int or not 0 <= receive_sequence <= 0xFFFFFFFF
                or type(max_pending) is not int or not 1 <= max_pending <= 128
                or type(max_pending_bytes) is not int or not 1 <= max_pending_bytes <= MAX_MESSAGE):
            raise ProtocolError("invalid SDK peer receive limits")
        self.send_control = send_control
        self.receive_sequence = receive_sequence
        self.max_pending, self.max_pending_bytes = max_pending, max_pending_bytes
        self.pending = {}
        self.pending_bytes = 0
        self.peer_last_sent = self.last_acknowledgement = None

    def accept(self, packet):
        if isinstance(packet, SdkPeerHello):
            return []
        if packet.command == 1:
            if len(packet.body) != 4:
                raise ProtocolError("invalid SDK peer counter announcement")
            self.peer_last_sent = struct.unpack("<I", packet.body)[0]
            return []
        if packet.command == 2:
            if packet.body:
                raise ProtocolError("invalid SDK peer acknowledgement")
            self.last_acknowledgement = packet.sequence
            return []
        if packet.command in (3, 4):
            response = packet.response()
            if response:
                self.send_control(response)
            return []
        if packet.command != 0:
            raise ProtocolError("unsupported SDK peer command")
        if not packet.sequence:
            return [packet.body]
        distance = packet.sequence - self.receive_sequence
        delivered = []
        if distance == 1:
            self.receive_sequence = packet.sequence
            delivered.append(packet.body)
        elif distance > 1 and packet.sequence not in self.pending:
            if (len(self.pending) >= self.max_pending
                    or self.pending_bytes + len(packet.body) > self.max_pending_bytes):
                raise ProtocolError("SDK peer reorder buffer limit exceeded")
            self.pending[packet.sequence] = packet.body
            self.pending_bytes += len(packet.body)
        elif distance > 1 and self.pending[packet.sequence] != packet.body:
            raise ProtocolError("conflicting SDK peer sequence")
        self.send_control(packet.response())
        while self.receive_sequence + 1 in self.pending:
            self.receive_sequence += 1
            body = self.pending.pop(self.receive_sequence)
            self.pending_bytes -= len(body)
            delivered.append(body)
        return delivered
