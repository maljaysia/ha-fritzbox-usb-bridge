# SPDX-License-Identifier: MIT
"""Offline tests for the Extra Thread Border Routers app: radio checks, instance planning, commands,
the ipset wrapper and adding border routers to Home Assistant."""
import asyncio
import os
import stat
import subprocess
import sys
import tempfile
import unittest

APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "extra_otbr")
sys.path.insert(0, APP)
import otbr_radios as X  # noqa: E402


def radio(name, address, **kw):
    return dict(kw, name=name, network_device=address)


class Radios(unittest.TestCase):
    def test_check(self):
        ok, problems = X.check_radios([
            radio("thread-2", " 127.0.0.1:6640 "),
            radio("Thread", "127.0.0.1:6641"),          # upper case
            radio("thread-2", "127.0.0.1:6642"),         # repeated name
            radio("thread-3", "127.0.0.1"),              # no port
            radio("thread-4", "127.0.0.1:6640"),         # address in use
            radio("thread_5", "[fd00::1]:6643"),
        ])
        self.assertEqual([r["name"] for r in ok], ["thread-2", "thread_5"])
        self.assertEqual(ok[0]["network_device"], "127.0.0.1:6640")
        self.assertEqual(len(problems), 4)

    def test_names_as_the_bridges(self):
        # Every device name the bridge accepts is a valid radio name here, in the schema too.
        import re
        sys.path.insert(0, os.path.join(APP, "..", "aura_bridge"))
        import run
        with open(os.path.join(APP, "config.yaml"), encoding="utf-8") as f:
            schema = re.search(r"- name: match\((.+)\)\n", f.read()).group(1)
        self.assertEqual(schema, X.NAME.pattern)
        self.assertEqual(run.NAME.pattern, X.NAME.pattern)

    def test_plan_keeps_numbers_and_ports(self):
        busy = {8083}
        free = lambda p: p not in busy  # noqa: E731
        insts, state, removed = X.plan([radio("a", "h:1"), radio("b", "h:2")], {}, free)
        self.assertEqual([(i.name, i.n, i.port, i.ifname) for i in insts],
                         [("a", 1, 8082, "wpan1"), ("b", 2, 8084, "wpan2")])
        self.assertEqual(removed, {})
        state["a"]["entry_id"] = "E1"
        # a is removed, c is added: b keeps 2/8084, c takes the free number 1 and port 8082.
        insts, state2, removed = X.plan([radio("b", "h:2"), radio("c", "h:3")], state, free)
        self.assertEqual([(i.name, i.n, i.port, i.network_device) for i in insts],
                         [("c", 1, 8082, "h:3"), ("b", 2, 8084, "h:2")])
        self.assertEqual(removed, {"a": {"n": 1, "port": 8082, "entry_id": "E1"}})
        self.assertEqual(state2["b"], {"n": 2, "port": 8084})

    def test_names_of_an_instance(self):
        i = X.Instance("thread-2", 3, 8084, "127.0.0.1:6640")
        self.assertEqual((i.ifname, i.pty, i.chain_in, i.chain_out),
                         ("wpan3", "/tmp/ttyOTBR3", "OTBR3_FORWARD_INGRESS", "OTBR3_FORWARD_EGRESS"))
        self.assertEqual(i.ipset("allow-dst-swap"), "otbr3-ingress-allow-dst-swap")
        self.assertLessEqual(len(X.Instance("x", 99, 1, "h:1").ipset("allow-dst-swap")), 31)  # ipset's limit
        self.assertEqual(i.data_dir, "/data/thread/thread-2")

    def test_commands(self):
        i = X.Instance("thread-2", 1, 8082, "127.0.0.1:6640")
        cmd = X.agent_command(i, "end0", "172.30.32.1", "info")
        self.assertEqual(cmd[0], "/opt/otbr-stable/sbin/otbr-agent")
        self.assertEqual(cmd[1:5], ["-I", "wpan1", "-B", "end0"])
        for pair in (["--data-path", "/data/thread/thread-2"], ["--rest-listen-address", "172.30.32.1"],
                     ["--rest-listen-port", "8082"]):
            self.assertIn(pair, [cmd[k:k + 2] for k in range(len(cmd))])
        self.assertIn("-d6", cmd)
        self.assertEqual(cmd[-2:], ["spinel+hdlc+uart:///tmp/ttyOTBR1?uart-baudrate=460800", "trel://end0"])
        self.assertEqual(X.socat_command(i)[2], "tcp:127.0.0.1:6640,connect-timeout=10,forever,interval=10")
        self.assertIn("link=/tmp/ttyOTBR1", X.socat_command(i)[3])
        env = X.agent_env(i, {"PATH": "/usr/bin"})
        self.assertEqual(env["OTBR_INSTANCE"], "1")
        self.assertTrue(env["PATH"].startswith(X.WRAPPERS + ":/opt/otbr-stable/sbin:"))

    def test_firewall(self):
        i = X.Instance("t", 2, 8083, "h:1")
        on = X.firewall_setup(i, True)
        self.assertIn(["-A", "OTBR2_FORWARD_INGRESS", "-m", "set", "--match-set", "otbr2-ingress-allow-dst", "dst",
                       "-j", "ACCEPT"], on)
        self.assertFalse(any("otbr-ingress-allow-dst" in c for c in on))   # never the official app's sets
        off = X.firewall_setup(i, False)
        self.assertFalse(any("DROP" in c for c in off))
        self.assertEqual(X.firewall_jumps(i), [(1, ["-o", "wpan2", "-j", "OTBR2_FORWARD_INGRESS"]),
                                               (2, ["-i", "wpan2", "-j", "OTBR2_FORWARD_EGRESS"])])

    def test_backbone_port(self):
        with tempfile.TemporaryDirectory() as d:
            udp6 = os.path.join(d, "udp6")
            with open(udp6, "w") as f:
                f.write("  sl  local_address                         remote_address                        st\n"
                        "  0: 00000000000000000000000000000000:F0BF 00000000000000000000000000000000:0000 07\n")
            self.assertTrue(X.udp_port_bound(61631, (udp6,)))
            self.assertFalse(X.udp_port_bound(49153, (udp6, os.path.join(d, "missing"))))

    def test_wait_for_official(self):
        self.assertTrue(X.wait_for_official({"state": "started", "boot": "manual"}, 99999))
        self.assertTrue(X.wait_for_official({"state": "stopped", "boot": "auto"}, 60))      # a boot
        self.assertFalse(X.wait_for_official({"state": "stopped", "boot": "auto"}, 99999))  # stopped by hand
        self.assertFalse(X.wait_for_official({"state": "stopped", "boot": "manual"}, 60))

    def test_no_backbone_border_router_without_its_port(self):
        ctx = X.Context(None, "end0", "172.30.32.1", "h", "homeassistant", "notice", True, {})
        r = X.Radio(X.Instance("t", 1, 8082, "h:1"), ctx)
        sent = []

        async def ot_ctl(*args):
            sent.append(args)
            return True, ["Done"]
        r.ot_ctl = ot_ctl

        async def run(lines):
            sent.clear()
            r.no_backbone = False
            reader = asyncio.StreamReader()
            reader.feed_data(lines)
            reader.feed_eof()
            await r.pump(reader, "")
            await r.configure()
        asyncio.run(run(b"[N] Mle-----------: Role detached -> router\n"))
        self.assertNotIn(("bbr", "disable"), sent)
        asyncio.run(run(b"[W] P-Udp---------: Failed to bind UDP socket to [::]:61631: Address already in use\n"
                        b"[W] BbrManager----: Start Backbone TMF agent: Failed\n"))
        self.assertEqual(sent[-1], ("bbr", "disable"))
        self.assertEqual(sent[0], ("trel", "enable"))

    def test_mdns_hostname(self):
        self.assertEqual(X.mdns_hostname("homeassistant", "thread_2"), "homeassistant-otbr-thread-2")
        self.assertLessEqual(len(X.mdns_hostname("h" * 60, "x")), 63)


class IpsetWrapper(unittest.TestCase):
    def run_wrapper(self, *args, instance="4"):
        with tempfile.TemporaryDirectory() as d:
            fake = os.path.join(d, "ipset")
            with open(fake, "w") as f:
                f.write('#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a"; done\n')
            os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC)
            env = {"PATH": "/usr/bin:/bin", "IPSET_BIN": fake}
            if instance is not None:
                env["OTBR_INSTANCE"] = instance
            return subprocess.run([os.path.join(APP, "bin", "ipset"), *args], env=env, capture_output=True,
                                  text=True)

    def test_renames_only_the_official_sets(self):
        r = self.run_wrapper("add", "otbr-ingress-allow-dst-swap", "fd00:1::/64", "-exist")
        self.assertEqual(r.stdout.split("\n")[:-1], ["add", "otbr4-ingress-allow-dst-swap", "fd00:1::/64", "-exist"])
        r = self.run_wrapper("swap", "otbr-ingress-deny-src", "otbr-ingress-deny-src-swap")
        self.assertEqual(r.stdout.split(), ["swap", "otbr4-ingress-deny-src", "otbr4-ingress-deny-src-swap"])
        r = self.run_wrapper("list", "other set", "")
        self.assertEqual(r.stdout.split("\n")[:-1], ["list", "other set", ""])

    def test_refuses_without_an_instance(self):
        # Never fall back to the official app's sets.
        r = self.run_wrapper("flush", "otbr-ingress-allow-dst", instance=None)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")


class FakeApi:
    """Answers the Home Assistant API calls of the OpenThread Border Router setup."""

    def __init__(self, answer, entries=()):
        self.answer, self.entries, self.calls = answer, list(entries), []

    def core(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == "POST" and path == "/config/config_entries/flow":
            return {"type": "form", "flow_id": "F1", "step_id": "user"}
        if method == "POST" and path == "/config/config_entries/flow/F1":
            return self.answer
        if method == "GET" and path == "/config/config_entries/entry":
            return self.entries
        return None


class HomeAssistant(unittest.TestCase):
    def test_added(self):
        api = FakeApi({"type": "create_entry", "result": {"entry_id": "E9"}})
        self.assertEqual(X.add_to_home_assistant(api, "http://h:8082"), ("added", "E9"))
        self.assertEqual(api.calls[1], ("POST", "/config/config_entries/flow/F1", {"url": "http://h:8082"}))

    def test_already_there(self):
        api = FakeApi({"type": "form", "errors": {"base": "already_configured"}})
        self.assertEqual(X.add_to_home_assistant(api, "http://h:8082"), ("exists", None))
        self.assertIn(("DELETE", "/config/config_entries/flow/F1", None), api.calls)   # the form is closed

    def test_cannot_connect(self):
        api = FakeApi({"type": "form", "errors": {"base": "cannot_connect"}})
        with self.assertRaises(X.ApiError):
            X.add_to_home_assistant(api, "http://h:8082")

    def test_entry_kept(self):
        api = FakeApi(None, entries=[{"entry_id": "E1", "domain": "otbr"}, {"entry_id": "E2", "domain": "zha"}])
        self.assertTrue(X.entry_exists(api, "E1"))
        self.assertFalse(X.entry_exists(api, "E2"))

    def test_radio_adds_itself_once(self):
        ctx = X.Context(FakeApi({"type": "create_entry", "result": {"entry_id": "E5"}}), "end0", "172.30.32.1",
                        "local-extra-otbr", "homeassistant", "notice", True, {"t": {"n": 1, "port": 8082}})
        ctx.save_state = lambda: None
        r = X.Radio(X.Instance("t", 1, 8082, "h:1"), ctx)
        r.ensure_in_home_assistant()
        self.assertEqual(ctx.state["t"]["entry_id"], "E5")
        self.assertIn(("POST", "/config/config_entries/flow/F1", {"url": "http://local-extra-otbr:8082"}),
                      ctx.api.calls)
        # Next start: the entry is still there, so no new setup.
        ctx.api = FakeApi(None, entries=[{"entry_id": "E5", "domain": "otbr"}])
        r.ensure_in_home_assistant()
        self.assertEqual([c[0] for c in ctx.api.calls], ["GET"])


class FollowOfficialApp(unittest.TestCase):
    """.github/scripts/follow_otbr.py: moving the app to the official app's newest release."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, os.path.join(APP, "..", ".github", "scripts"))
        import follow_otbr
        cls.F = follow_otbr

    def test_newest(self):
        tags = ["3.4.0", "8f3e2a1", "3.10.0", "3.9.2", "sha-1234", "3.10.0-beta"]
        self.assertEqual(self.F.newest(tags), "3.10.0")      # by number, not as text
        self.assertIsNone(self.F.newest(["8f3e2a1"]))

    def test_bump(self):
        F = self.F
        self.assertEqual(F.bump_dockerfile("# x\nARG OTBR_VERSION=3.5.0\nFROM a:${OTBR_VERSION}\n", "3.6.0"),
                         "# x\nARG OTBR_VERSION=3.6.0\nFROM a:${OTBR_VERSION}\n")
        self.assertEqual(F.bump_config('name: "X"\nversion: "1.0.9"\nslug: x\n'),
                         ('name: "X"\nversion: "1.0.10"\nslug: x\n', "1.0.10"))
        log = "# Changelog\n\n## 1.0.0\n\nFirst release.\n"
        self.assertEqual(F.bump_changelog(log, "1.0.1", "3.6.0"),
                         "# Changelog\n\n## 1.0.1\n\n- Built on the official OpenThread Border Router app 3.6.0.\n\n"
                         "## 1.0.0\n\nFirst release.\n")
        self.assertFalse(F.has_unreleased(log))
        # Unreleased changes are released with it: the workflow then leaves the merge to a person.
        log = "# Changelog\n\n## Unreleased\n\n- A fix.\n\n## 1.0.0\n\nFirst release.\n"
        self.assertTrue(F.has_unreleased(log))
        self.assertEqual(F.bump_changelog(log, "1.0.1", "3.6.0"),
                         "# Changelog\n\n## 1.0.1\n\n- A fix.\n- Built on the official OpenThread Border Router app "
                         "3.6.0.\n\n## 1.0.0\n\nFirst release.\n")

    def test_the_files_match(self):
        # The patterns find what the app's files hold today.
        with open(os.path.join(APP, "Dockerfile"), encoding="utf-8") as f:
            self.assertRegex(self.F.BASE.search(f.read()).group(1), self.F.SEMVER)
        with open(os.path.join(APP, "config.yaml"), encoding="utf-8") as f:
            self.assertIsNotNone(self.F.VERSION.search(f.read()))


if __name__ == "__main__":
    unittest.main()
