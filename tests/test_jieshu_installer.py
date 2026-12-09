import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

if importlib.util.find_spec("fcntl") is None:
    raise unittest.SkipTest("jieshu targets Linux.")

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("jieshu", ROOT / "jieshu.py")
jieshu = importlib.util.module_from_spec(spec)
spec.loader.exec_module(jieshu)

REF = "a" * 40


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        for name, value in {"STATE": root, "WGS": root / "wg", "MAIN": root / "main.env"}.items():
            override = patch.object(jieshu, name, value)
            override.start()
            self.addCleanup(override.stop)
        jieshu.WGS.mkdir()
        self.app = jieshu.Deployment()
        self.app.ref = REF

    def test_wg_tunnel_and_stats_order(self):
        self.assertEqual(self.app.plan(("wg-tools", "vless-traffic", "socks5-traffic")),
                         ["vless", "wg-vps", "wg-tools", "socks5", "vless-traffic", "socks5-traffic"])

    def test_legacy_payloads_include_node_code_and_exclude_business_data(self):
        payloads = jieshu.legacy_payloads(ROOT)
        self.assertEqual(set(payloads), {"vless", "wg-vps", "wg-tools"})
        self.assertEqual(payloads["wg-vps"][jieshu.BIN / "jieshu-wg"], (ROOT / "wg-reconcile.py").read_bytes())
        self.assertEqual(payloads["vless"][Path("/usr/local/lib/jieshu-portstate.py")],
                         (ROOT / "jieshu-portstate.py").read_bytes())
        paths = set().union(*(files.keys() for files in payloads.values()))
        self.assertFalse(any(path.is_relative_to(jieshu.VLESS_STATE) or path.name == "xray" for path in paths))

    def test_bootstrap_pins_both_copy_lines(self):
        for args in [("enroll", "id", "public-key", "-", 51820),
                     ("finish", "id", "public-key", "nat-key", "10.66.66.3/24", "-")]:
            line = jieshu.bootstrap_line(REF, *args)
            self.assertNotIn("\n", line)
            self.assertIn(f"/{REF}/jieshu.sh", line)
            self.assertIn(f"--ref {REF} {args[0]} ", line)

    @patch.object(jieshu, "save")
    def test_waiting_for_wg_defers_selected_components(self, save):
        plan = {"steps": ["vless", "wg-vps", "wg-tools", "portbw"], "wait_wg": True, "update": False}
        with patch.object(self.app, "component") as install, patch.object(self.app, "print_nat_line") as output:
            self.app.continue_plan(plan)
        self.assertEqual([call.args[0] for call in install.call_args_list], ["vless", "wg-vps"])
        output.assert_called_once_with(plan)
        self.assertEqual(save.call_count, 2)

    @patch.object(jieshu, "installed", return_value=True)
    def test_equivalent_component_skips_installer(self, installed):
        self.app.versions.write_text(json.dumps({"vless": {"fingerprint": self.app.fingerprint("vless")}}))
        with patch.object(self.app, "script") as script:
            self.app.component("vless", {})
        script.assert_not_called()

    @patch.object(jieshu, "installed", return_value=True)
    def test_nat_resume_preserves_the_original_intent(self, installed):
        intent = jieshu.STATE / "nat-init.json"
        intent.write_text(json.dumps({"ref": REF, "listen": 44000}))
        with patch.object(self.app, "component") as component:
            with self.assertRaises(jieshu.Failure):
                self.app.prepare_exit(43000)
            self.app.prepare_exit(44000)
        component.assert_called_once_with("nat", {"listen": 44000, "retry_component": "nat"})
        self.assertFalse(intent.exists())

    @patch.object(jieshu, "ensure_iproute2")
    @patch.object(jieshu, "run")
    def test_nat_refuses_overlapping_connected_network(self, run, ensure):
        run.return_value = json.dumps([{"ifname": "wg-other", "addr_info": [
            {"local": "10.66.66.4", "prefixlen": 24}]}])
        with self.assertRaisesRegex(jieshu.Failure, "wg-other"):
            jieshu.check_wg_network("wg-exit", "10.66.66.2/24")

    def test_existing_gateway_cannot_be_replaced_by_finish(self):
        parent = jieshu.WGS / "wg-nat.jieshu"
        parent.mkdir()
        (parent / "state.json").write_text(json.dumps({"address": "10.66.66.3/24",
            "peers": {"gateway": {"key": "current", "host": "", "port": 0}}}))
        with self.assertRaises(jieshu.Failure):
            self.app.apply_receipt({"nat": "different", "address": "10.66.66.3/24", "endpoint": "-"})


if __name__ == "__main__":
    unittest.main()
