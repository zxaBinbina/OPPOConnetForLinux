"""SDK registration and grants owned by one established control connection.

Socket selection and the Oray/TLS handshake belong to the network owner. This
class never guesses a peer key, public address or permission license from the
cloud login string. It can register and issue businesses only on that owner's
explicitly established connection.
"""
import ipaddress
import time

from remote_protocol import ProtocolError
from remote_sdk_binding import SdkBusinessRegistry
from remote_sdk_endpoints import SDK_BUILD, advertise_sdk_endpoints, parse_sdk_endpoints, registration_extra_fields
from remote_sdk_protocol import (CLIENT_REGISTER_RESULT, ClientBootstrap, ClientListenState,
                                 ClientRegisterRequest, ClientRegisterResult, SdkStream)


class SdkClientRegistration:
    def __init__(self, send, *, close_transport=lambda: None, clock=time.monotonic,
                 timeout=30, registry=None):
        if type(timeout) not in (int, float) or not 0 < timeout <= 300:
            raise ProtocolError("invalid SDK client registration timeout")
        self.send, self.close_transport, self.clock = send, close_transport, clock
        self.timeout = timeout
        self.registry = registry if registry is not None else SdkBusinessRegistry(clock=clock, timeout=timeout)
        self.state = "new"
        self.result = self.bootstrap = None
        self.endpoints = ()
        self.deadline = 0
        self.stream = SdkStream()
        self.listeners = 0

    @property
    def registered(self):
        return self.state == "registered"

    def start(self, registration, *, established=False, listen_address, listen_port, sdk_build=SDK_BUILD):
        if established is not True or self.state != "new":
            raise ProtocolError("established SDK control connection required")
        bootstrap = ClientBootstrap.from_registration(registration)
        endpoints = parse_sdk_endpoints(bootstrap.addresses)
        try:
            address = ipaddress.IPv4Address(listen_address)
        except (ValueError, TypeError):
            raise ProtocolError("invalid SDK local listen address") from None
        request = ClientRegisterRequest(address, listen_port, sdk_build, bootstrap.license(),
                                        registration_extra_fields(bootstrap.addresses))
        data = request.message().encode()
        self.bootstrap, self.endpoints = bootstrap, endpoints
        self.deadline = self.clock() + self.timeout
        self.state = "registering"
        try:
            self.send(data)
        except Exception:
            self.close()
            raise

    def check(self):
        if self.state not in ("registering", "registered"):
            raise ProtocolError("SDK control connection is not open")
        if self.state == "registering" and self.clock() >= self.deadline:
            self.close()
            raise ProtocolError("SDK client registration timed out")

    def feed(self, data):
        self.check()
        try:
            remaining = []
            for message in self.stream.feed(data):
                if message.kind != CLIENT_REGISTER_RESULT:
                    if not self.registered:
                        raise ProtocolError("SDK register result required before control traffic")
                    remaining.append(message)
                    continue
                result = ClientRegisterResult.decode(message)
                if result.code:
                    raise ProtocolError("SDK client registration rejected")
                if self.result is not None and result != self.result:
                    raise ProtocolError("conflicting SDK client register result")
                self.result, self.state = result, "registered"
            return remaining
        except Exception:
            self.close()
            raise

    def issue(self, owner, session_types, *, authorized=False, address=None, license):
        self.check()
        if not self.registered:
            raise ProtocolError("successful SDK registration required before issuing businesses")
        if address is None:
            address = advertise_sdk_endpoints(self.bootstrap.addresses, self.result.route_number)
        else:
            parse_sdk_endpoints(address)
        bindings = self.registry.issue(owner, session_types, authorized=authorized)
        try:
            response = self.registry.response_body(address, license)
            for _ in bindings:
                self.listeners += 1
                self.send(ClientListenState(True).message().encode())
            return response
        except Exception:
            self.close()
            raise

    def stop_businesses(self):
        listeners, self.listeners = self.listeners, 0
        # Revoke before any network write, so even a failed stop notification
        # cannot leave a usable opening name behind.
        self.registry.revoke()
        if self.registered:
            try:
                for _ in range(listeners):
                    self.send(ClientListenState(False).message().encode())
            except Exception:
                self._close_transport()
                raise

    def close(self, *, keep_bound=False):
        if self.state == "closed":
            return
        if keep_bound:
            # Losing the listener stops new grants. Existing peer transports
            # retain their own already bound businesses until the session ends.
            self.listeners = 0
            for binding in self.registry.bindings:
                if binding.connection is None:
                    binding.revoke()
            self._close_transport()
            return
        try:
            self.stop_businesses()
        finally:
            if self.state != "closed":
                self._close_transport()

    def _close_transport(self):
        self.state = "closed"
        self.result = self.bootstrap = None
        self.endpoints = ()
        self.deadline = 0
        self.stream = SdkStream()
        self.close_transport()
