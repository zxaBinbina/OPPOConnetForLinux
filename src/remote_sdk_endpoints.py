"""PHSRC endpoints and the native SDK's alphanumeric-only percent encoder."""
from dataclasses import dataclass, field
import ipaddress
from urllib.parse import urlsplit

from remote_protocol import ProtocolError

SDK_BUILD = 32945  # sl-net-p2p.dll 2.0.0.32945 in the pinned official profile
SCHEMES = {"PHSRC": "udp", "PHSRC_HTTP": "tcp", "PHSRC_HTTPS": "tls"}


def sdk_percent_encode(value):
    if not isinstance(value, str) or "\0" in value:
        raise ProtocolError("invalid SDK escaped string")
    try:
        data = value.encode("utf-8")
    except UnicodeEncodeError:
        raise ProtocolError("invalid SDK escaped string encoding") from None
    if len(data) > 66048:
        raise ProtocolError("SDK escaped string limit exceeded")
    # 0x1800c2d10 preserves only ASCII digits and letters, including when
    # encoding host names. urllib.quote always leaves ._-~ unescaped.
    return "".join(chr(byte) if 48 <= byte <= 57 or 65 <= byte <= 90 or 97 <= byte <= 122
                   else f"%{byte:02X}" for byte in data)


@dataclass(frozen=True)
class SdkEndpoint:
    scheme: str
    host: str = field(repr=False)
    port: int

    @property
    def transport(self):
        return SCHEMES[self.scheme]

    def address(self):
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.scheme}://{host}:{self.port}"


def parse_sdk_endpoints(addresses):
    if (not isinstance(addresses, str) or not addresses or len(addresses) > 4096
            or any(ord(char) <= 32 or ord(char) == 127 for char in addresses)):
        raise ProtocolError("invalid SDK endpoint list")
    entries = addresses.split(";")
    if entries[-1] == "":
        entries.pop()
    if not entries or len(entries) > 16 or any(not entry for entry in entries):
        raise ProtocolError("invalid SDK endpoint list")
    endpoints = []
    for entry in entries:
        scheme, separator, authority = entry.partition("://")
        scheme = scheme.upper()
        if separator != "://" or scheme not in SCHEMES:
            raise ProtocolError("unsupported SDK endpoint scheme")
        # '_' is not a URI scheme character. Split PHSRC_HTTPS ourselves,
        # then use urlsplit only for the authority, including bracketed IPv6.
        try:
            parsed = urlsplit("tcp://" + authority)
            host, port = parsed.hostname, parsed.port
        except ValueError:
            raise ProtocolError("invalid SDK endpoint authority") from None
        if (not host or port is None or not 1 <= port <= 65535
                or parsed.username is not None or parsed.password is not None
                or any(char in authority for char in "/?#%")):
            raise ProtocolError("invalid SDK endpoint authority")
        host_part, _, port_part = authority.rpartition(":")
        expected_host = f"[{host}]" if ":" in host else host
        if host_part.lower() != expected_host or not port_part.isascii() or not port_part.isdigit():
            raise ProtocolError("invalid SDK endpoint authority")
        if ":" in host:
            try:
                ipaddress.IPv6Address(host)
            except ValueError:
                raise ProtocolError("invalid SDK IPv6 endpoint") from None
        elif (len(host) > 253 or any(not label or len(label) > 63
                or label.startswith("-") or label.endswith("-")
                or any(not (char.isascii() and (char.isalnum() or char == "-")) for char in label)
                for label in host.rstrip(".").split("."))):
            raise ProtocolError("invalid SDK endpoint host")
        endpoint = SdkEndpoint(scheme, host, port)
        if endpoint not in endpoints:
            endpoints.append(endpoint)
    return tuple(endpoints)


def registration_extra_fields(addresses):
    parse_sdk_endpoints(addresses)
    return ("host=" + sdk_percent_encode(addresses) + ";").encode("ascii")


def advertise_sdk_endpoints(addresses, route_number, *, unreliable=False):
    """Address returned by the SDK after successful PHSRC registration."""
    endpoints = parse_sdk_endpoints(addresses)
    if type(route_number) is not int or not 1 <= route_number <= 0xFFFFFFFF:
        raise ProtocolError("SDK registration did not supply a route number")
    routes = []
    for endpoint in endpoints:
        try:
            ipaddress.ip_address(endpoint.host)
        except ValueError:
            # 0x18015c1f0 prefixes the DNS hostname with the assigned route
            # number. Literal addresses carry it after the authority.
            routes.append(f"{endpoint.scheme}://{route_number}.{endpoint.host}:{endpoint.port}/;")
        else:
            routes.append(f"{endpoint.address()}/{route_number}/;")
    return "".join(routes) + "UsingMultiChannel://MP;" + ("UR://;" if unreliable else "")
