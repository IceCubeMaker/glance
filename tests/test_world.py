import json
import subprocess
import unittest
from unittest import mock

from glance import tools, world

W = 1 << 30
UNIT = 1 << 28

TAILSCALE = json.dumps(
    {
        "Self": {
            "ID": "self",
            "HostName": "gamebox",
            "DNSName": "gamebox.tailnet.ts.net.",
            "TailscaleIPs": ["100.64.0.1"],
        },
        "Peer": {
            "p1": {
                "ID": "p1",
                "HostName": "myhost",
                "DNSName": "myhost.tailnet.ts.net.",
                "OS": "linux",
                "Online": True,
                "TailscaleIPs": ["100.64.0.2"],
                "LastSeen": "2026-12-30T10:00:00Z",
            },
            "p2": {
                "ID": "p2",
                "HostName": "pixel",
                "DNSName": "pixel.tailnet.ts.net.",
                "OS": "android",
                "Online": False,
                "TailscaleIPs": ["100.64.0.3"],
                "LastSeen": "2026-12-29T08:00:00Z",
            },
        },
    }
)
ROUTE = json.dumps([{"dst": "default", "gateway": "192.168.1.1", "dev": "enp3s0"}])
NEIGH = json.dumps(
    [
        {
            "dst": "192.168.1.1",
            "dev": "enp3s0",
            "lladdr": "aa:bb:cc:dd:ee:01",
            "state": ["REACHABLE"],
        },
        {
            "dst": "192.168.1.68",
            "dev": "enp3s0",
            "lladdr": "aa:bb:cc:dd:ee:02",
            "state": ["REACHABLE"],
        },
        {
            "dst": "192.168.1.99",
            "dev": "enp3s0",
            "lladdr": "aa:bb:cc:dd:ee:03",
            "state": ["FAILED"],
        },
        {
            "dst": "fe80::1",
            "dev": "enp3s0",
            "lladdr": "aa:bb:cc:dd:ee:04",
            "state": ["REACHABLE"],
        },
        {
            "dst": "100.64.0.3",
            "dev": "tailscale0",
            "lladdr": "",
            "state": ["REACHABLE"],
        },
    ]
)
PRINTERS_V = """device for Brother_HL-1210W: socket://192.168.1.68:9100
device for USB_Printer: usb://Brother/HL-L2340D?serial=123
"""
PRINTERS_P = """printer Brother_HL-1210W is idle.  enabled since Mon Dec 29 10:00:00 2026
printer USB_Printer disabled since Mon Dec 29 11:00:00 2026
"""
BT_PAIRED = """Device 80:99:E7:24:3C:95 WH-1000XM5
Device 11:22:33:44:55:66 Keyboard
"""
BT_CONNECTED = """Device 80:99:E7:24:3C:95 WH-1000XM5
"""
LSUSB = """Bus 001 Device 001: ID 1d6b:0002 Linux Foundation 2.0 root hub
Bus 001 Device 002: ID 05e3:0608 Genesys Logic, Inc. Hub
Bus 001 Device 003: ID 046d:c52b Logitech, Inc. Unifying Receiver
"""
MOUNTS = """/dev/sdb1 /run/media/alice/Backup vfat rw 0 0
/dev/nvme0n1p2 /mnt/photos ext4 ro 0 0
/dev/sda1 / ext4 rw 0 0
tmpfs /run tmpfs rw 0 0
"""
GITHUB = json.dumps(
    [
        {
            "name": "nixos-config",
            "diskUsage": 2048,
            "primaryLanguage": "Nix",
            "pushedAt": "2026-12-30T00:00:00Z",
            "isPrivate": False,
            "url": "https://github.com/alice/dotfiles",
        },
        {
            "name": "tiny",
            "diskUsage": 0,
            "primaryLanguage": None,
            "pushedAt": None,
            "isPrivate": True,
            "url": "https://github.com/alice/tiny",
        },
    ]
)
CANNED = {
    "tailscale": TAILSCALE,
    "route": ROUTE,
    "neigh": NEIGH,
    "printers_v": PRINTERS_V,
    "printers_p": PRINTERS_P,
    "bluetooth_paired": BT_PAIRED,
    "bluetooth_connected": BT_CONNECTED,
    "usb": LSUSB,
    "github": GITHUB,
}


def canned_run(cmd, **kw):
    for key, text in CANNED.items():
        if cmd == world.COMMANDS[key]:
            return subprocess.CompletedProcess(cmd, 0, text, "")
    return subprocess.CompletedProcess(cmd, 1, "", "")


class World(unittest.TestCase):
    def setUp(self):
        world._CACHE.clear()

    def test_parse_tailscale(self):
        """Self is excluded; linux peers are servers, others are offline-aware tailnet devices."""
        entries = world.parse_tailscale(TAILSCALE)
        self.assertEqual([e["name"] for e in entries], ["myhost", "pixel"])
        self.assertEqual(
            entries[0]["device"],
            {
                "kind": "server",
                "online": True,
                "address": "100.64.0.2",
                "detail": {"os": "linux", "dns": "myhost.tailnet.ts.net"},
            },
        )
        self.assertEqual(entries[1]["device"]["kind"], "tailnet")
        self.assertFalse(entries[1]["device"]["online"])
        self.assertEqual(
            entries[1]["device"]["detail"]["last_seen"], "2026-12-29T08:00:00Z"
        )
        self.assertEqual(entries[0]["used"], UNIT)
        self.assertEqual(world.parse_tailscale("not json"), [])

    def test_parse_network(self):
        """Router comes first; failed, link-local and tailnet neighbours are skipped."""
        entries = world.parse_network(ROUTE, NEIGH, skip=["100.64.0.3"])
        self.assertEqual(
            [e["name"] for e in entries], ["router 192.168.1.1", "192.168.1.68"]
        )
        self.assertEqual(
            entries[0]["device"],
            {
                "kind": "router",
                "online": True,
                "address": "192.168.1.1",
                "detail": {"mac": "aa:bb:cc:dd:ee:01", "dev": "enp3s0"},
            },
        )
        self.assertEqual(entries[1]["device"]["kind"], "lan")
        self.assertEqual(world.parse_network(ROUTE, NEIGH), entries)

    def test_parse_printers(self):
        entries = world.parse_printers(PRINTERS_V, PRINTERS_P)
        self.assertEqual(
            [e["name"] for e in entries], ["Brother_HL-1210W", "USB_Printer"]
        )
        self.assertEqual(
            entries[0]["device"],
            {
                "kind": "printer",
                "online": True,
                "address": "192.168.1.68",
                "detail": {"uri": "socket://192.168.1.68:9100", "state": "idle"},
            },
        )
        self.assertEqual(entries[1]["device"]["address"], "")
        self.assertFalse(entries[1]["device"]["online"])
        self.assertEqual(entries[1]["device"]["detail"]["state"], "disabled")

    def test_parse_bluetooth(self):
        entries = world.parse_bluetooth(BT_PAIRED, BT_CONNECTED)
        self.assertEqual([e["name"] for e in entries], ["WH-1000XM5", "Keyboard"])
        self.assertEqual(entries[0]["device"]["kind"], "bluetooth")
        self.assertTrue(entries[0]["device"]["online"])
        self.assertEqual(entries[0]["device"]["address"], "80:99:E7:24:3C:95")
        self.assertFalse(entries[1]["device"]["online"])
        self.assertEqual(entries[1]["device"]["address"], "11:22:33:44:55:66")

    def test_parse_usb(self):
        entries = world.parse_usb(LSUSB, MOUNTS)
        self.assertEqual(
            [e["name"] for e in entries],
            ["Logitech, Inc. Unifying Receiver", "Backup", "photos"],
        )
        self.assertEqual(
            entries[0]["device"],
            {
                "kind": "usb",
                "online": True,
                "address": "",
                "detail": {"id": "046d:c52b", "bus": "001"},
            },
        )
        self.assertEqual(
            entries[1]["device"],
            {
                "kind": "drive",
                "online": True,
                "address": "",
                "detail": {"mount": "/run/media/alice/Backup", "dev": "/dev/sdb1"},
            },
        )
        self.assertEqual(entries[2]["device"]["detail"]["dev"], "/dev/nvme0n1p2")

    def test_parse_github(self):
        entries = world.parse_github(GITHUB)
        self.assertEqual([e["name"] for e in entries], ["nixos-config", "tiny"])
        self.assertEqual(entries[0]["used"], 2048 * 1024 * 64)
        self.assertEqual(entries[1]["used"], 1 << 26)
        self.assertEqual(
            entries[0]["device"],
            {
                "kind": "repo",
                "online": True,
                "address": "",
                "detail": {
                    "language": "Nix",
                    "pushed": "2026-12-30T00:00:00Z",
                    "private": "no",
                    "url": "https://github.com/alice/dotfiles",
                },
            },
        )
        self.assertEqual(entries[1]["device"]["detail"]["private"], "yes")
        # newer gh returns primaryLanguage as {"name": "Python"}
        nested = json.loads(GITHUB)
        nested[0]["primaryLanguage"] = {"name": "Python"}
        self.assertEqual(
            world.parse_github(json.dumps(nested))[0]["device"]["detail"]["language"],
            "Python",
        )

    def test_unique_names(self):
        items = [
            world._leaf(n, "lan", True, "", {})
            for n in ("box", "box", "box (2)", "box")
        ]
        self.assertEqual(
            [e["name"] for e in world.unique_names(items)],
            ["box", "box (2)", "box (2) (2)", "box (3)"],
        )

    def test_world_root(self):
        d = world.list_world("@")
        self.assertEqual(set(d), {"path", "parent", "entries", "more", "measuring"})
        self.assertEqual(d["path"], "@")
        self.assertIsNone(d["parent"])
        self.assertEqual(d["more"], 0)
        self.assertFalse(d["measuring"])
        self.assertEqual(
            [e["name"] for e in d["entries"]],
            ["This PC", "servers", "devices", "github"],
        )
        self.assertEqual(
            d["entries"][0],
            {"name": "This PC", "path": "/", "dir": True, "used": 50 * W, "area": "pc"},
        )
        self.assertEqual(
            [e["used"] for e in d["entries"]], [50 * W, 20 * W, 18 * W, 12 * W]
        )
        self.assertEqual(
            [e["area"] for e in d["entries"][1:]], ["servers", "devices", "github"]
        )

    def test_bad_path(self):
        with self.assertRaises(tools.ToolError):
            world.list_world("@/nope")

    def test_listings(self):
        with (
            mock.patch("subprocess.run", side_effect=canned_run),
            mock.patch.object(world, "_mounts_text", return_value=MOUNTS),
        ):
            servers = world.list_world("@/servers")
            self.assertEqual(servers["parent"], "@")
            self.assertEqual([e["name"] for e in servers["entries"]], ["myhost"])
            self.assertNotIn("dir", servers["entries"][0])

            devices = world.list_world("@/devices")
            self.assertEqual(devices["parent"], "@")
            self.assertEqual(
                [e["name"] for e in devices["entries"]],
                ["network", "tailnet", "printers", "bluetooth", "usb"],
            )
            self.assertTrue(all(e["dir"] for e in devices["entries"]))
            self.assertEqual(
                [e["used"] for e in devices["entries"]],
                [2 * UNIT, UNIT, 2 * UNIT, 2 * UNIT, 3 * UNIT],
            )

            net = world.list_world("@/devices/network")
            self.assertEqual(net["parent"], "@/devices")
            self.assertEqual(
                [e["name"] for e in net["entries"]],
                ["router 192.168.1.1", "192.168.1.68"],
            )

            tailnet = world.list_world("@/devices/tailnet")
            self.assertEqual(tailnet["parent"], "@/devices")
            self.assertEqual([e["name"] for e in tailnet["entries"]], ["pixel"])

            for path, expected in (
                ("@/devices/printers", ["Brother_HL-1210W", "USB_Printer"]),
                ("@/devices/bluetooth", ["WH-1000XM5", "Keyboard"]),
                (
                    "@/devices/usb",
                    ["Logitech, Inc. Unifying Receiver", "Backup", "photos"],
                ),
                ("@/github", ["nixos-config", "tiny"]),
            ):
                d = world.list_world(path)
                self.assertEqual(
                    d["parent"], "@/devices" if path.startswith("@/devices/") else "@"
                )
                self.assertEqual([e["name"] for e in d["entries"]], expected, path)
                self.assertEqual(d["more"], 0)
                self.assertFalse(d["measuring"])

    def test_missing_binary_gives_empty_groups(self):
        with (
            mock.patch("subprocess.run", side_effect=FileNotFoundError("tailscale")),
            mock.patch.object(world, "_mounts_text", return_value=""),
        ):
            self.assertEqual(world.list_world("@/servers")["entries"], [])
            self.assertEqual(world.list_world("@/devices")["entries"], [])
            for path in (
                "@/devices/network",
                "@/devices/tailnet",
                "@/devices/printers",
                "@/devices/bluetooth",
                "@/devices/usb",
                "@/github",
            ):
                self.assertEqual(world.list_world(path)["entries"], [], path)

    def test_cache(self):
        with mock.patch("subprocess.run", side_effect=canned_run) as run:
            first = world.list_world("@/github")["entries"]
            second = world.list_world("@/github")["entries"]
            self.assertEqual(first, second)
            gh = world.COMMANDS["github"]
            self.assertEqual(sum(1 for c in run.call_args_list if c.args[0] == gh), 1)
            world._CACHE["github"] = (world.time.monotonic() - world.GH_TTL - 1, first)
            world.list_world("@/github")
            self.assertEqual(sum(1 for c in run.call_args_list if c.args[0] == gh), 2)
            self.assertEqual(world.TTL, 30)



class WorldGrants(unittest.TestCase):
    def test_world_paths_cannot_be_granted(self):
        from glance import tools
        out = tools.normalize_grants([{"path": "@/devices/printers/x", "mode": "rw"}, {"path": "@", "mode": "ro"},
                                      {"path": "relative", "mode": "ro"}, {"path": "/tmp/x", "mode": "rw"}])
        self.assertEqual(out, [{"path": "/tmp/x", "mode": "rw"}])



class WorldServers(unittest.TestCase):
    def test_reachable_servers_become_folders(self):
        from unittest import mock
        from glance import remote
        peers = [world._leaf("myserver", "server", True, "100.1.1.1", {"os": "linux", "dns": "myserver.tail.ts.net"}),
                 world._leaf("Gamebox", "server", True, "100.1.1.2", {"os": "linux", "dns": "gamebox.tail.ts.net"}),
                 world._leaf("old", "server", False, "100.1.1.3", {"os": "linux", "dns": "old.tail.ts.net"})]
        with mock.patch.object(remote, "reachable", side_effect=lambda h: h == "myserver") as r:
            out = world._servers(peers)
        self.assertEqual(sorted(c.args[0] for c in r.call_args_list), ["gamebox", "myserver"])   # offline ones not tried
        self.assertTrue(out[0].get("dir"))
        self.assertEqual(out[0]["device"]["detail"]["ssh"], "myserver")
        self.assertFalse(out[1].get("dir"))
        self.assertEqual(out[1]["device"]["detail"]["ssh"], "does not answer over ssh")
        self.assertFalse(out[2].get("dir"))
        self.assertNotIn("ssh", peers[0]["device"]["detail"])   # the cached entries are not changed


if __name__ == "__main__":
    unittest.main()
