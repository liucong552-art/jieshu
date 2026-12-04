import io
from contextlib import redirect_stderr
from pathlib import Path
import runpy
import unittest
from unittest.mock import Mock, patch


SOURCE = Path(__file__).resolve().parents[1] / 'portbw-tbf' / 'portbw.py'
with patch.object(Path, 'read_text', return_value='test-boot'):
    portbw = runpy.run_path(str(SOURCE))


class SaturationTest(unittest.TestCase):
    def test_repeated_short_dips_are_included_in_the_average(self):
        window = portbw['Saturation'](60)
        for second in range(60):
            # Seven 1-second dips would leave fewer than 60 qualifying seconds
            # under the previous per-sample rule, even over its 66-second window.
            speed = 25 if second % 9 == 4 else 40
            duration, mean, ready = window.add(second, second + 1, speed, True, 40)
            self.assertEqual(ready, second == 59)
        self.assertEqual(duration, 60)
        self.assertEqual(mean, 38.25)

    def test_low_speed_cannot_trigger_with_queue_pressure(self):
        window = portbw['Saturation'](60)
        for second in range(80):
            _, _, ready = window.add(second, second + 1, 35.2, True, 40)
            self.assertFalse(ready)

    def test_a_few_pressure_samples_do_not_make_a_full_window(self):
        window = portbw['Saturation'](60)
        for second in range(80):
            pressure = second % 3 != 0
            _, _, ready = window.add(second, second + 1, 40, pressure, 40)
            self.assertFalse(ready)

    def test_idle_gap_resets_the_window(self):
        window = portbw['Saturation'](8)
        for second in range(7):
            window.add(second, second + 1, 40, True, 40)
        for second in range(7, 11):
            window.add(second, second + 1, 0, False, 40)
        self.assertEqual(window.add(11, 12, 40, True, 40), (1, 40, False))


class KernelVerificationTest(unittest.TestCase):
    def test_low_rate_and_rounded_high_rate(self):
        for rate, burst in ((1_000, 2048), (2_500_000_000, 312480), (100_000_000_000, 12499200)):
            with self.subTest(rate=rate):
                qdisc = {'kind': 'tbf', 'handle': '1:',
                         'options': {'rate': rate // 8, 'burst': burst, 'lat': 160000}}
                self.assertTrue(portbw['matches_shape'](qdisc, rate))
                qdisc['options']['rate'] += 1
                self.assertFalse(portbw['matches_shape'](qdisc, rate))

    def test_earlier_filters_are_checked_only_for_overlapping_traffic(self):
        overlaps = portbw['overlaps_earlier_filter']
        row = {'kind': 'flower', 'protocol': 'ip', 'pref': 10,
               'options': {'keys': {'ip_proto': 'tcp', 'src_port': 40001}}}
        self.assertTrue(overlaps(row, '40001', 'down'))
        self.assertFalse(overlaps(row, '40002', 'down'))
        row['pref'] = 200
        self.assertFalse(overlaps(row, '40001', 'down'))
        wildcard = {'kind': 'bpf', 'protocol': 'all', 'pref': 10, 'options': {}}
        self.assertTrue(overlaps(wildcard, '40001', 'down'))


class InterruptedDeletionTest(unittest.TestCase):
    def test_record_is_removed_only_after_both_directions_are_clean(self):
        for fail_down in (False, True):
            with self.subTest(fail_down=fail_down):
                port = '40001'
                conf = {'iface': 'test', 'ports': {port: portbw['policy_data']({'up': 0, 'down': 0})}}
                info = {}
                kernel = Mock()
                kernel.healthy.return_value = False
                if fail_down:
                    kernel.configure.side_effect = [None, portbw['Error']('cleanup failed')]
                save_state = Mock()
                with patch.dict(portbw['Watcher'].run.__globals__, {
                    'Kernel': Mock(return_value=kernel),
                    'qdiscs': lambda: [],
                    'clock': lambda: 1,
                    'save': save_state,
                    'save_runtime': Mock(),
                }), redirect_stderr(io.StringIO()):
                    portbw['Watcher']().run(conf, info)
                self.assertEqual(kernel.configure.call_count, 2)
                self.assertEqual(port in conf['ports'], fail_down)
                self.assertEqual(port in info, fail_down)
                self.assertEqual(save_state.call_count, int(not fail_down))


if __name__ == '__main__':
    unittest.main()
