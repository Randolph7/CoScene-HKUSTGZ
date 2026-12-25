import io
import json
import os
import unittest
from unittest.mock import patch

from agent import lan_peer, tools

CIDR = "10.4.0.0/16"
IFACES = ["wlan0"]


def state(address, online=True):
    peer = dict(ID="node", HostName="jetson", DNSName="jetson.example.ts.net.",
                Online=online, CurAddr=address, Addrs=None, TailscaleIPs=["100.80.0.1"])
    return dict(BackendState="Running", Peer={"key": peer})


def mesh(identity):
    return io.BytesIO(json.dumps(dict(nodes=[dict(id=identity, self=True)])).encode())


class LanTests(unittest.TestCase):
    def test_reject_logout_ambiguous_offline_and_bad_cidr(self):
        ambiguous = state("")
        ambiguous["Peer"]["other"] = ambiguous["Peer"]["key"]
        for status in ({"BackendState": "NeedsLogin"}, ambiguous, state("", False)):
            with self.assertRaises(RuntimeError):
                lan_peer.select_peer(status, "jetson")
        with self.assertRaises(ValueError):
            list(lan_peer.lan_addresses(["10.4.1.2"], "0.0.0.0/0", IFACES))

    @patch.object(lan_peer, "route_to")
    def test_block_overlay_wrong_interface_off_lan_and_public(self, route):
        route.side_effect = [dict(dev="tailscale0", prefsrc="10.4.1.3"),
                             dict(dev="wlan0", prefsrc="192.168.1.1")]
        self.assertEqual(list(lan_peer.lan_addresses(
            ["100.80.0.1", "203.0.113.1", "10.4.2.2", "10.4.2.3", "::1"], CIDR, IFACES)), [])
        self.assertEqual(route.call_count, 2)

    @patch.object(lan_peer.direct, "open")
    @patch.object(lan_peer, "route_to", return_value=dict(dev="wlan0", prefsrc="10.4.1.5"))
    @patch.object(lan_peer, "command")
    @patch.object(lan_peer.subprocess, "run")
    def test_refresh_on_missing_or_stale_address(self, ping, command, route, http):
        ping.return_value.stdout = b"pong via DERP(test)"
        command.side_effect = [state(""), state("10.4.1.7:41641"),
                               state("10.4.1.7:41641"), state("10.4.2.8:41641")]
        http.side_effect = [mesh("correct"), mesh("wrong"), mesh("correct")]
        with patch.dict(os.environ, AGENT_NODE_PEER="jetson", AGENT_LAN_CIDR=CIDR,
                        AGENT_NODE_ID="correct", AGENT_NODE_URL="http://invalid"):
            self.assertEqual(tools.node_url(), "http://10.4.1.7:8765")
            self.assertEqual(tools.node_url(), "http://10.4.2.8:8765")
        self.assertEqual(ping.call_count, 2)

    @patch.object(lan_peer, "route_to", return_value=dict(dev="wlan0", prefsrc="10.4.1.5"))
    @patch.object(lan_peer, "command", return_value=state(""))
    @patch.object(lan_peer.subprocess, "run")
    def test_direct_ping_metadata(self, ping, command, route):
        ping.return_value.stdout = b"pong via DERP(test)\npong via 10.4.3.2:41641 in 4ms"
        self.assertEqual(lan_peer.discover("jetson", CIDR, IFACES), "10.4.3.2")

    @patch.object(lan_peer, "endpoints", return_value=["10.4.1.7"])
    @patch.object(lan_peer.direct, "open", return_value=mesh("wrong"))
    def test_wrong_node_cannot_receive_query(self, http, endpoints):
        with patch.dict(os.environ, AGENT_NODE_PEER="jetson", AGENT_LAN_CIDR=CIDR,
                        AGENT_NODE_ID="right"):
            with self.assertRaises(RuntimeError):
                tools.search_photos("private")
        http.assert_called_once_with("http://10.4.1.7:8765/api/mesh", timeout=3)
