import importlib.util
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if importlib.util.find_spec("fcntl") is None:
    raise unittest.SkipTest("The lifecycle commands target Linux.")

spec = importlib.util.spec_from_file_location("managed_socks5", ROOT / "socks5.py")
socks = importlib.util.module_from_spec(spec)
spec.loader.exec_module(socks)


class CycleTests(unittest.TestCase):
    def test_same_policy_for_vless_and_socks5(self):
        bash = shutil.which("bash")
        if not bash:
            self.skipTest("bash unavailable")
        vless = (ROOT / "vless.sh").read_text(encoding="utf-8")
        function = vless[vless.index("vr_pq_cycle()"):vless.index("# The temp lock is held")]
        day = 86400
        start = 1730000000
        cases = ((30, 10, 0, 0), (31, 10, 0, start + 30*day),
                 (61, 35, 0, start + 60*day), (90, 40, start + 60*day, start + 60*day))
        for duration, today, existing, expected in cases:
            with self.subTest(duration=duration, today=today):
                expires = start + duration*day
                now = start + today*day
                self.assertEqual(socks.quota_deadline(start, expires, existing, now), expected)
                args = [str(v) for v in (start, expires, 30*day if existing else 0, existing, now)]
                result = subprocess.check_output([bash, "-c", function + '\nvr_pq_cycle "$@"', "cycle", *args],
                                                 text=True)
                self.assertEqual([int(value) for value in result.split()], [30*day if expected else 0, expected])

    @patch.object(socks, "systemctl", return_value=None)
    @patch.object(socks, "atomic_json")
    def test_renewal_preserves_usage_and_identity(self, commit, service):
        now = 1730000000
        node = {"phase": "active", "id": "demo", "instance": "unchanged", "created": now-10,
                "expires": now+29*86400, "seconds": 29*86400+10,
                "quota": {"original": 100, "saved": 81, "reset_at": 0}}
        with patch.object(socks.time, "time", return_value=now):
            socks.update_expiry(node, 2*86400)
        self.assertEqual(node["quota"]["saved"], 81)
        self.assertEqual(node["quota"]["reset_at"], node["created"] + socks.D30)
        self.assertEqual(node["instance"], "unchanged")
        commit.assert_called_once()

    def test_expired_node_is_not_renewed(self):
        with patch.object(socks.time, "time", return_value=500), self.assertRaises(socks.Fail):
            socks.update_expiry({"expires": 500, "phase": "active"}, 1)


if __name__ == "__main__":
    unittest.main()
