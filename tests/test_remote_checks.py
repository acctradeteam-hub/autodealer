"""07.12: телефон не достаёт до программы на Mac, хотя Tailscale подключён — окно на Mac говорит почему (синтетика)."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from lot_analyzer import app, remote

ROOT = Path(__file__).resolve().parent.parent
COSTS = ROOT / "config" / "costs.json"
APPS = """ALF: total number of apps = 2

1 :  /Applications/Google Chrome.app
 \t ( Allow incoming connections )

2 :  /Library/Frameworks/Python.framework/Versions/3.14/Resources/Python.app
 \t ( Block incoming connections )
"""


class FirewallNoteTest(unittest.TestCase):
    def test_parse(self) -> None:
        off = "Firewall is disabled. (State = 0)"
        on = "Firewall is enabled. (State = 1)"
        self.assertEqual(remote.firewall_note(off, "", APPS), "")
        self.assertIn("запрещает Python", remote.firewall_note(on, "Block all DISABLED!", APPS))
        self.assertEqual(remote.firewall_note(on, "Block all DISABLED!", APPS.replace("Block incoming", "Allow incoming")), "")
        self.assertIn("разрешения для Python в нём нет", remote.firewall_note(on, "", APPS.split("2 :")[0]))
        self.assertIn("никакие входящие", remote.firewall_note(on, "Block all ENABLED!", APPS))


class ChecksAndSeenTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.patch = mock.patch.object(remote, "SETTINGS_PATH", self.tmp / "remote.json")
        self.patch.start()
        remote._checks.update(at=0.0, list=[])
        remote.STATE.update(bound="", seen=0.0, seen_from="")

    def tearDown(self) -> None:
        self.patch.stop()
        remote._checks.update(at=0.0, list=[])
        remote.STATE.update(bound="", seen=0.0, seen_from="")

    def test_shields_up_and_status(self) -> None:
        def run(cmd, timeout=5.0):
            return json.dumps({"ShieldsUp": True}) if cmd[1:] == ["debug", "prefs"] else ""
        with mock.patch.object(remote, "_run", side_effect=run), mock.patch.object(remote.sys, "platform", "linux"):
            got = remote.checks(now=1000.0)
        self.assertTrue(any("Shields Up" in c for c in got))
        self.assertEqual(remote.checks(now=1050.0), got)                                   # раз в 2 минуты
        remote.set_enabled(True)
        self.assertIn("checks", remote.status())

    def test_phone_request_is_seen(self) -> None:
        remote.set_enabled(True)
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_remote_handler([self.tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/login?ping=1").read()
        finally:
            server.shutdown()
        self.assertTrue(remote.STATE["seen"] > 0)
        self.assertEqual(remote.STATE["seen_from"], "127.0.0.1")
        for part in ("с телефона запросов ещё не было", "последний запрос с телефона", "'вкл ⚠'"):
            self.assertIn(part, app.PAGE)


if __name__ == "__main__":
    unittest.main()
