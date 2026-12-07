from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network


@dataclass(frozen=True)
class StaticNetwork:
    address: str
    mask: str
    gateway: str

    def describe(self):
        return f"{self.address} / {self.mask} · 网关 {self.gateway}"


def validate_static_network(address, mask, gateway, local_addresses=()):
    try:
        ip = IPv4Address(address.strip())
        netmask = IPv4Address(mask.strip())
        network = IPv4Network(f"{ip}/{netmask}", strict=False)
        if network.netmask != netmask:
            raise ValueError
    except ValueError:
        raise ValueError("请输入有效的 IPv4 地址和连续的点分十进制子网掩码。") from None

    def usable(candidate):
        return (
            candidate in network and candidate not in (network.network_address, network.broadcast_address)
            and not (candidate.is_unspecified or candidate.is_loopback or candidate.is_multicast or candidate.is_reserved)
        )

    if not usable(ip):
        raise ValueError("相机 IP 必须是该子网内可用的主机地址。")
    if str(ip) in local_addresses:
        raise ValueError("相机 IP 与本机活动网卡地址相同。")
    try:
        router = IPv4Address(gateway.strip() or "0.0.0.0")
    except ValueError:
        raise ValueError("请输入有效的 IPv4 网关，或留空。") from None
    if not router.is_unspecified and (router == ip or not usable(router)):
        raise ValueError("网关必须是同子网内的其他可用主机地址。")
    return StaticNetwork(str(ip), str(netmask), str(router))
