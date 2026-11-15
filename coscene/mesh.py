"""Peer discovery: mDNS on the LAN, plus optional static peers for networks that block multicast."""
from __future__ import annotations

import socket
import threading
import time

import httpx
from zeroconf import IPVersion, ServiceBrowser, ServiceInfo, ServiceStateChange, Zeroconf

from .config import _ip_rank

STYPE = "_coscene._tcp.local."


class Mesh:
    def __init__(self, cfg, ip: str, text_model: str | None = None):
        self.cfg, self.ip = cfg, ip
        self.text_model = text_model
        self.peers: dict[str, dict] = {}       # node_id -> {id,name,url,clip,face,source,seen}
        self.lock = threading.Lock()
        self.zc: Zeroconf | None = None

    @property
    def self_url(self) -> str:
        return f"http://{self.ip}:{self.cfg.port}"

    def start(self):
        try:
            self.zc = Zeroconf(ip_version=IPVersion.V4Only)
            inst = f"{self.cfg.name}-{self.cfg.node_id[:6]}"
            props = {"id": self.cfg.node_id, "name": self.cfg.name,
                     "clip": self.cfg.clip_id, "face": self.cfg.face_id,
                     "power": str(self.cfg.power), "helper": "1" if self.cfg.helper else "0"}
            if self.text_model:
                props["text"] = self.text_model
            info = ServiceInfo(
                STYPE, f"{inst}.{STYPE}",
                addresses=[socket.inet_aton(self.ip)], port=self.cfg.port,
                properties=props,
                server=f"{inst}.local.",
            )
            self.zc.register_service(info)
            ServiceBrowser(self.zc, STYPE, handlers=[self._on_change])
            print(f"[mesh] mDNS announced as {inst} at {self.self_url}")
        except Exception as e:
            print(f"[mesh] mDNS unavailable ({e}); static peers only")
        if self.cfg.peers:
            threading.Thread(target=self._poll_static, daemon=True, name="static-peers").start()

    def stop(self):
        if self.zc:
            self.zc.unregister_all_services()
            self.zc.close()

    # ------------------------------------------------------------------
    def _on_change(self, zeroconf, service_type, name, state_change):
        if state_change is ServiceStateChange.Removed:
            with self.lock:
                for k, p in list(self.peers.items()):
                    if p.get("mdns_name") == name:
                        del self.peers[k]
                        print(f"[mesh] - {p['name']}")
            return
        info = zeroconf.get_service_info(service_type, name, timeout=3000)
        if not info:
            return
        props = {k.decode(): (v.decode() if v else "") for k, v in info.properties.items()}
        nid = props.get("id")
        if not nid or nid == self.cfg.node_id:
            return
        addrs = info.parsed_addresses(IPVersion.V4Only)
        if not addrs:
            return
        addr = min(addrs, key=_ip_rank)
        if addr.startswith("127."):     # a peer announcing loopback is unreachable from here
            return
        peer = {"id": nid, "name": props.get("name", name), "url": f"http://{addr}:{info.port}",
                "clip": props.get("clip"), "face": props.get("face"), "source": "mdns",
                "text": props.get("text"),
                "power": float(props.get("power") or 1), "helper": props.get("helper", "1") == "1",
                "mdns_name": name, "seen": time.time()}
        with self.lock:
            is_new = nid not in self.peers
            self.peers[nid] = peer
        if is_new:
            print(f"[mesh] + {peer['name']} {peer['url']}")

    def _poll_static(self):
        while True:
            for url in self.cfg.peers:
                try:
                    info = httpx.get(f"{url}/api/info", timeout=3, trust_env=False).json()
                    if info["id"] == self.cfg.node_id:
                        continue
                    with self.lock:
                        is_new = info["id"] not in self.peers
                        self.peers[info["id"]] = {
                            "id": info["id"], "name": info["name"], "url": url,
                            "clip": info["models"]["clip"], "face": info["models"]["face"],
                            "text": info["models"].get("text"),
                            "source": "static", "seen": time.time(),
                            "power": info.get("power", 1), "helper": info.get("helper", True)}
                    if is_new:
                        print(f"[mesh] + {info['name']} {url} (static)")
                except Exception:
                    pass
            time.sleep(15)

    def list(self) -> list[dict]:
        with self.lock:
            return list(self.peers.values())
