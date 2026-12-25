"""Resolve a Tailscale peer to a verified campus IPv4 endpoint. Never proxy application traffic."""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


direct = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


def command(*args):
    result = subprocess.run(args, capture_output=True, timeout=20 if args[0] == "powershell.exe" else 6,
                            check=True)
    return json.loads(result.stdout)


def select_peer(status, name):
    if status.get("BackendState") != "Running":
        raise RuntimeError("Tailscale 未登录或尚未就绪")
    matches = []
    for peer in (status.get("Peer") or {}).values():
        dns = peer.get("DNSName", "").rstrip(".").lower()
        if name.rstrip(".").lower() in {dns, dns.split(".")[0], peer.get("HostName", "").lower(),
                                       peer.get("ID", "").lower()}:
            matches.append(peer)
    if not name or len(matches) != 1 or not matches[0].get("Online"):
        raise RuntimeError("请确认对端已上线且名称唯一")
    return matches[0]


def peer_addresses(peer):
    candidates = [peer.get("CurAddr"), *(peer.get("Addrs") or [])]
    return list(dict.fromkeys(addr.rpartition(":")[0] for addr in candidates if addr))


def route_to(address):
    if sys.platform != "win32":
        return command("ip", "-j", "route", "get", address)[0]
    script = (
        "$ErrorActionPreference='Stop';"
        "$OutputEncoding=[Console]::OutputEncoding=[Text.UTF8Encoding]::new();"
        f"$src=Find-NetRoute -RemoteIPAddress {ipaddress.IPv4Address(address)} | "
        "Where-Object { $_.IPAddress } | Select-Object -First 1;"
        "$nic=Get-NetAdapter -Physical | Where-Object { $_.ifIndex -eq $src.InterfaceIndex };"
        "if ($nic) { @{dev=$nic.Name;prefsrc=$src.IPAddress} | ConvertTo-Json -Compress }"
    )
    return command("powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script)


def lan_addresses(addresses, cidr, interfaces):
    network = ipaddress.IPv4Network(cidr)
    if not any(network.subnet_of(ipaddress.IPv4Network(private))
               for private in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        raise ValueError("必须显式指定局域网私有网段")
    for address in addresses:
        try:
            destination = ipaddress.IPv4Address(address)
        except ValueError:
            continue
        if destination not in network or destination in (network.network_address, network.broadcast_address):
            continue
        try:
            route = route_to(address)
            if (route["dev"] in interfaces and not route["dev"].startswith("tailscale")
                    and ipaddress.IPv4Address(route["prefsrc"]) in network):
                yield address
        except (subprocess.SubprocessError, IndexError, KeyError, ValueError):
            continue


def endpoints(name, cidr, interfaces):
    cli = shutil.which("tailscale") or "tailscale"
    peer = select_peer(command(cli, "status", "--json"), name)
    seen = set()
    for address in lan_addresses(peer_addresses(peer), cidr, interfaces):
        seen.add(address)
        yield address
    ips = peer.get("TailscaleIPs") or []
    if ips:
        target = str(ipaddress.ip_address(ips[0]))
        ping = subprocess.run([cli, "ping", "--c=3", "--timeout=1s", target],
                              capture_output=True, timeout=7, check=False)
        fresh = select_peer(command(cli, "status", "--json"), name)
        if fresh.get("ID") != peer.get("ID"):
            raise RuntimeError("对端身份已变更")
        direct_ips = re.findall(rb"\bvia ([0-9.]+):\d+\b", ping.stdout)
        candidates = [address.decode("ascii") for address in direct_ips] + peer_addresses(fresh)
        for address in lan_addresses(candidates, cidr, interfaces):
            if address not in seen:
                yield address


def discover(name, cidr, interfaces, node_id=None):
    for address in endpoints(name, cidr, interfaces):
        if node_id is None:
            return address
        url = f"http://{address}:8765"
        try:
            with direct.open(url + "/api/mesh", timeout=3) as response:
                mesh = json.loads(response.read(262145))
            if any(node.get("self") and node.get("id") == node_id for node in mesh["nodes"]):
                return url
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    raise RuntimeError("没有符合局域网范围、路由和身份要求的地址，已停止连接")


def node_url():
    node_id = os.environ["AGENT_NODE_ID"].strip()
    if not node_id:
        raise ValueError("缺少 AGENT_NODE_ID")
    return discover(os.environ["AGENT_NODE_PEER"], os.environ["AGENT_LAN_CIDR"],
                    os.environ.get("AGENT_LAN_IFACES", "wlan0,eth0").split(","), node_id)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("peer")
    parser.add_argument("--cidr", required=True)
    parser.add_argument("--interfaces", default="Wi-Fi,WLAN,Ethernet" if sys.platform == "win32"
                        else "wlan0,eth0")
    parser.add_argument("--node-id")
    options = parser.parse_args()
    print(discover(options.peer, options.cidr, options.interfaces.split(","), options.node_id))
