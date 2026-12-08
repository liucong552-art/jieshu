import importlib.util
from contextlib import nullcontext
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

if importlib.util.find_spec("fcntl") is None:
    raise unittest.SkipTest("The lifecycle commands target Linux.")

spec = importlib.util.spec_from_file_location(
    "lifecycle_policy", Path(__file__).resolve().parents[1] / "jieshu-portstate.py")
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)


class PolicyDispatchTests(unittest.TestCase):
    def test_manage_reaches_the_command_and_propagates_failure(self):
        owner = "b" * 32
        with patch.object(sys, "argv", ["ports", "manage", "443", owner, "command"]), \
                patch.object(policy, "locked", return_value=nullcontext()), \
                patch.object(policy, "identity_at", return_value=owner), \
                patch.object(policy.subprocess, "run", return_value=Mock(returncode=7)) as run:
            self.assertEqual(policy.main(), 7)
        self.assertEqual(run.call_args.args[0], ["command"])
        self.assertEqual(run.call_args.kwargs["env"]["JIESHU_RULE_OWNER"], owner)

    def test_owner_change_never_launches_the_command(self):
        with patch.object(sys, "argv", ["ports", "manage", "443", "a"*32, "command"]), \
                patch.object(policy, "locked", return_value=nullcontext()), \
                patch.object(policy, "identity_at", return_value="b"*32), \
                patch.object(policy.subprocess, "run") as run, \
                self.assertRaises(policy.PortError):
            policy.main()
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
