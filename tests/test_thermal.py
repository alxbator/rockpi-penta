"""Tests of thermal.py: the config keys, fan levels, hysteresis and disk
temperatures.

The smartctl answers in samples/*.json are reconstructed from the
smartmontools 7.3 source (smartctl.cpp, ataprint.cpp, atacmds.cpp), not
captured on the board. The parser relies only on what that source fixes: the
exit status chosen with -n standby,3 and temperature.current. Real answers
from the board can replace the samples as they are.
"""
import configparser
import contextlib
import io
import json
import os
import shlex
import shutil
import stat
import tempfile
import time
import unittest
from unittest import mock

from tests import sample_path
import thermal
from thermal import ASLEEP, Reading

CPU = {'lv0': 35, 'lv1': 40, 'lv2': 45, 'lv3': 50}
HDD = {'lv0': 40, 'lv1': 45, 'lv2': 50, 'lv3': 55}
SSD = {'lv0': 50, 'lv1': 55, 'lv2': 60, 'lv3': 65}


def make_conf(hysteresis=3):
    return {'fan': dict(CPU, hysteresis=hysteresis), 'fan-hdd': dict(HDD), 'fan-ssd': dict(SSD)}


def read_sample(name):
    with open(sample_path(name), 'rb') as f:
        output = f.read()
    return json.loads(output)['smartctl']['exit_status'], output


def quiet():
    """Swallow what the code under test prints."""
    return contextlib.redirect_stdout(io.StringIO())


class ConfTest(unittest.TestCase):

    def read(self, text):
        cfg = configparser.ConfigParser()
        cfg.read_string(text)
        with quiet() as out:
            conf = thermal.read_conf(cfg)
        return conf, out.getvalue()

    def test_old_config_without_new_sections(self):
        with open(sample_path('old.conf')) as f:
            conf, out = self.read(f.read())
        self.assertEqual(conf, {'fan-hdd': HDD, 'fan-ssd': SSD, 'fan': {'hysteresis': 3}})
        self.assertEqual(out, '')

    def test_empty_config(self):
        conf, _ = self.read('')
        self.assertEqual(conf, {'fan-hdd': HDD, 'fan-ssd': SSD, 'fan': {'hysteresis': 3}})

    def test_new_keys_are_read(self):
        conf, _ = self.read('[fan]\nlv0 = 30\nhysteresis = 0\n'
                            '[fan-hdd]\nlv0 = 38\nlv3 = 52.5\n'
                            '[fan-ssd]\nlv1 = 58\n')
        self.assertEqual(conf['fan'], {'hysteresis': 0})
        self.assertEqual(conf['fan-hdd'], dict(HDD, lv0=38, lv3=52.5))
        self.assertEqual(conf['fan-ssd'], dict(SSD, lv1=58))

    def test_broken_key_falls_back_on_its_own(self):
        conf, out = self.read('[fan]\nhysteresis = -2\n'
                              '[fan-hdd]\nlv0 = hot\nlv1 = 47\nlv2 = 50%\n')
        self.assertEqual(conf['fan-hdd'], dict(HDD, lv1=47))
        self.assertEqual(conf['fan']['hysteresis'], 0)
        self.assertIn('[fan-hdd] lv0', out)
        self.assertIn('[fan-hdd] lv2', out)


class LevelTest(unittest.TestCase):

    def test_thresholds(self):
        levels = [thermal.raw_level(t, HDD) for t in (20, 39.9, 40, 44, 45, 50, 54, 55, 70)]
        self.assertEqual(levels, [0, 0, 1, 1, 2, 3, 3, 4, 4])

    def test_hdd_and_ssd_with_the_same_temperature(self):
        self.assertEqual(thermal.raw_level(52, HDD), 3)
        self.assertEqual(thermal.raw_level(52, SSD), 1)

    def test_rises_at_once(self):
        self.assertEqual(thermal.next_level(50, HDD, 1, 3), 3)
        self.assertEqual(thermal.next_level(45, HDD, 1, 3), 2)

    def test_falls_only_hysteresis_below_the_threshold(self):
        # Level 2 starts at 45.
        self.assertEqual(thermal.next_level(44, HDD, 2, 3), 2)
        self.assertEqual(thermal.next_level(42.5, HDD, 2, 3), 2)
        self.assertEqual(thermal.next_level(42, HDD, 2, 3), 1)
        self.assertEqual(thermal.next_level(36, HDD, 2, 3), 0)

    def test_falls_several_steps_at_once(self):
        self.assertEqual(thermal.next_level(30, HDD, 4, 3), 0)
        self.assertEqual(thermal.next_level(46, HDD, 4, 3), 2)
        # 52 is 3 below 55 (level 4) but not below 50 (level 3).
        self.assertEqual(thermal.next_level(52, HDD, 4, 3), 3)

    def test_zero_hysteresis_is_plain_thresholds(self):
        self.assertEqual(thermal.next_level(44.9, HDD, 2, 0), 1)
        self.assertEqual(thermal.next_level(45, HDD, 2, 0), 2)


class FanControlTest(unittest.TestCase):

    def setUp(self):
        self.control = thermal.FanControl()
        self.conf = make_conf()

    def poll(self, *readings):
        return self.control.update(readings, self.conf)

    def test_first_poll_is_logged(self):
        self.assertEqual(self.poll(Reading('cpu', 'CPU', 30)), 'fan off: cpu 30°C')
        self.assertIsNone(self.poll(Reading('cpu', 'CPU', 31)))

    def test_cpu_only_as_before(self):
        # What the service did before the disks: no disks, no smartctl.
        for temp, dc in ((30, 0.999), (35, 0.75), (40, 0.5), (45, 0.25), (50, 0)):
            control = thermal.FanControl()
            control.update([Reading('cpu', 'CPU', temp)], make_conf(hysteresis=0))
            self.assertEqual(control.dc, dc, temp)

    def test_all_disks_asleep(self):
        line = self.poll(Reading('cpu', 'CPU', 33), Reading('sda', 'HDD', None),
                         Reading('sdb', 'HDD', None), Reading('sdc', 'SSD', None))
        self.assertEqual(line, 'fan off: cpu 33°C')
        self.assertEqual(self.control.dc, 0.999)

    def test_hot_hdd_cold_cpu(self):
        self.poll(Reading('cpu', 'CPU', 33), Reading('sda', 'HDD', None))
        line = self.poll(Reading('cpu', 'CPU', 33), Reading('sda', 'HDD', 46))
        self.assertEqual(line, 'fan 50%: sda (HDD) 46°C')
        self.assertEqual(self.control.dc, 0.5)

    def test_highest_level_wins(self):
        line = self.poll(Reading('cpu', 'CPU', 46.25), Reading('sda', 'HDD', 41),
                         Reading('sdc', 'SSD', 51))
        self.assertEqual(line, 'fan 75%: cpu 46.2°C')
        self.assertEqual(self.control.levels, {'cpu': 3, 'sda': 1, 'sdc': 1})

    def test_hdd_and_ssd_with_the_same_temperature(self):
        line = self.poll(Reading('cpu', 'CPU', 30), Reading('sda', 'HDD', 52),
                         Reading('sdc', 'SSD', 52))
        self.assertEqual(line, 'fan 75%: sda (HDD) 52°C')
        self.assertEqual(self.control.levels, {'cpu': 0, 'sda': 3, 'sdc': 1})

    def test_hysteresis_near_a_threshold(self):
        lines = [self.poll(Reading('cpu', 'CPU', 30), Reading('sda', 'HDD', t))
                 for t in (39, 40, 39, 40, 39, 38, 40, 39, 37)]
        self.assertEqual([line for line in lines if line], [
            'fan off: cpu 30°C',
            'fan 25%: sda (HDD) 40°C',
            'fan off: sda (HDD) 37°C',
        ])

    def test_without_hysteresis_the_fan_flaps(self):
        self.conf['fan']['hysteresis'] = 0
        lines = [self.poll(Reading('cpu', 'CPU', 30), Reading('sda', 'HDD', t))
                 for t in (40, 39, 40, 39)]
        self.assertEqual(lines, ['fan 25%: sda (HDD) 40°C', 'fan off: sda (HDD) 39°C',
                                 'fan 25%: sda (HDD) 40°C', 'fan off: sda (HDD) 39°C'])

    def test_hysteresis_on_the_cpu(self):
        lines = [self.poll(Reading('cpu', 'CPU', t)) for t in (40.5, 39.0, 38.1, 37.0)]
        self.assertEqual(lines, ['fan 50%: cpu 40.5°C', None, None, 'fan 25%: cpu 37°C'])

    def test_disk_falls_asleep_at_full_speed(self):
        self.poll(Reading('cpu', 'CPU', 30), Reading('sda', 'HDD', 56))
        self.assertEqual(self.control.level, 4)
        # Asleep: its demand goes at once, no hysteresis.
        line = self.poll(Reading('cpu', 'CPU', 30), Reading('sda', 'HDD', None))
        self.assertEqual(line, 'fan off: cpu 30°C')
        # Awake again at 53: a fresh start at 75%. Had it remembered 100%,
        # 53 would have held it there (only 2 below 55).
        line = self.poll(Reading('cpu', 'CPU', 30), Reading('sda', 'HDD', 53))
        self.assertEqual(line, 'fan 75%: sda (HDD) 53°C')

    def test_disk_falls_asleep_while_another_needs_the_fan(self):
        self.poll(Reading('cpu', 'CPU', 30), Reading('sda', 'HDD', 56), Reading('sdb', 'HDD', 46))
        line = self.poll(Reading('cpu', 'CPU', 30), Reading('sda', 'HDD', None),
                         Reading('sdb', 'HDD', 46))
        self.assertEqual(line, 'fan 50%: sdb (HDD) 46°C')

    def test_unplugged_disk_drops_at_once(self):
        self.poll(Reading('cpu', 'CPU', 30), Reading('sdd', 'HDD', 50))
        self.assertEqual(self.poll(Reading('cpu', 'CPU', 30)), 'fan off: cpu 30°C')

    def test_reset_logs_again(self):
        self.poll(Reading('cpu', 'CPU', 30))
        self.control.reset()
        self.assertEqual(self.poll(Reading('cpu', 'CPU', 30)), 'fan off: cpu 30°C')


class ParseSmartctlTest(unittest.TestCase):

    def parse(self, name):
        return thermal.parse_smartctl(*read_sample(name))

    def test_spinning_hdd(self):
        # Seagate: 190 and 194 both hold the temperature.
        self.assertEqual(self.parse('hdd-active.json'), 46)

    def test_ssd_with_temperature_in_190_only(self):
        self.assertEqual(self.parse('ssd-active.json'), 35)

    def test_sleeping_disk(self):
        self.assertIs(self.parse('standby.json'), ASLEEP)

    def test_missing_device_is_not_asleep(self):
        # Exit status 2, as for a sleeping disk with plain -n standby.
        self.assertIsNone(self.parse('no-device.json'))

    def test_usb_bridge_without_smart(self):
        self.assertIsNone(self.parse('usb-unknown-bridge.json'))

    def test_garbage(self):
        for output in (b'', b'Segmentation fault\n', b'\xff\xfe\x00', b'[]', b'null',
                       b'{"temperature": {"cur', b'{"temperature": null}',
                       b'{"temperature": {"current": "hot"}}',
                       b'{"temperature": {"current": true}}',
                       b'{"temperature": {"current": 0}}',
                       b'{"temperature": {"current": 128}}',
                       b'{"temperature": {"current": -5}}'):
            self.assertIsNone(thermal.parse_smartctl(0, output), output)


class ReadDiskTempsTest(unittest.TestCase):
    """read_disk_temps() against a fake /sys/block and a fake smartctl."""

    HANG = 'exec sleep 30'

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.sys_block = os.path.join(self.tmp, 'block')
        self.log = os.path.join(self.tmp, 'smartctl.log')
        self.smartctl = os.path.join(self.tmp, 'smartctl')
        self.cases = {}
        os.mkdir(self.sys_block)
        thermal._logged.clear()

    def disk(self, name, rotational, answer=None):
        queue = os.path.join(self.sys_block, name, 'queue')
        os.makedirs(queue)
        if rotational is not None:
            with open(os.path.join(queue, 'rotational'), 'w') as f:
                f.write(f'{rotational}\n')
        if answer:
            self.cases['/dev/' + name] = answer

    @staticmethod
    def sample(name):
        status, _ = read_sample(name)
        return f'cat {shlex.quote(sample_path(name))}; exit {status}'

    @staticmethod
    def prints(output, status=0):
        return f'printf %s {shlex.quote(output)}; exit {status}'

    def read(self, timeout=10):
        lines = ['#!/bin/sh',
                 f'echo "$*" >> {shlex.quote(self.log)}',
                 'for dev; do :; done',
                 'case "$dev" in']
        lines += [f'  {dev}) {action} ;;' for dev, action in self.cases.items()]
        lines += ['  *) exit 2 ;;', 'esac']
        with open(self.smartctl, 'w') as f:
            f.write('\n'.join(lines) + '\n')
        os.chmod(self.smartctl, stat.S_IRWXU)
        with quiet():
            return thermal.read_disk_temps(self.sys_block, self.smartctl, timeout)

    def calls(self):
        with open(self.log) as f:
            return f.read().splitlines()

    def test_disks(self):
        self.disk('sda', 1, self.sample('hdd-active.json'))
        self.disk('sdb', 1, self.sample('standby.json'))
        self.disk('sdc', 0, self.sample('ssd-active.json'))
        self.disk('sdd', 1, self.sample('usb-unknown-bridge.json'))
        self.disk('sde', 1)                    # smartctl can't open it
        self.disk('sdf', None, self.sample('hdd-active.json'))  # going away
        self.disk('mmcblk0', 0, self.sample('ssd-active.json'))
        self.disk('loop0', 0, self.sample('ssd-active.json'))
        self.assertEqual(self.read(), [Reading('sda', 'HDD', 46), Reading('sdb', 'HDD', None),
                                       Reading('sdc', 'SSD', 35)])
        self.assertTrue(self.read()[1].asleep)

    def test_command_line(self):
        # The command checked on the board for not waking the disks, and
        # nothing more.
        self.disk('sda', 1, self.sample('hdd-active.json'))
        self.disk('sdb', 1, self.sample('standby.json'))
        self.read()
        self.assertEqual(self.calls(), ['-n standby,3 -j -A /dev/sda',
                                        '-n standby,3 -j -A /dev/sdb'])

    def test_all_asleep(self):
        for name in ('sda', 'sdb'):
            self.disk(name, 1, self.sample('standby.json'))
        self.disk('sdc', 0, self.sample('standby.json'))
        readings = self.read()
        self.assertEqual([r.name for r in readings], ['sda', 'sdb', 'sdc'])
        self.assertTrue(all(r.asleep for r in readings))

    def test_garbage_and_hang(self):
        self.disk('sda', 1, self.sample('hdd-active.json'))
        self.disk('sdb', 1, self.prints('{"temperature": {"cur'))
        self.disk('sdc', 0, self.HANG)
        self.disk('sdd', 1, self.prints('Segmentation fault\n', 139))
        # Not much shorter: macOS checks a new executable on its first run
        # for about half a second.
        start = time.monotonic()
        readings = self.read(timeout=3)
        self.assertLess(time.monotonic() - start, 8)
        self.assertEqual(readings, [Reading('sda', 'HDD', 46)])

    def test_hang_with_the_output_held_open(self):
        # A child keeps stdout open after smartctl is killed, as a process
        # stuck in the kernel would: give up on it instead of waiting.
        self.disk('sda', 1, '(sleep 3 &); exec sleep 30')
        start = time.monotonic()
        self.assertEqual(self.read(timeout=0.5), [])
        self.assertLess(time.monotonic() - start, 2.5)

    def test_no_disks(self):
        self.disk('mmcblk0', 0)
        self.assertEqual(self.read(), [])

    def test_smartctl_missing(self):
        self.disk('sda', 1)
        empty = os.path.join(self.tmp, 'empty')
        os.mkdir(empty)
        with mock.patch.dict(os.environ, {'PATH': empty}), quiet() as out:
            self.assertEqual(thermal.read_disk_temps(self.sys_block), [])
            self.assertEqual(thermal.read_disk_temps(self.sys_block), [])
        self.assertEqual(out.getvalue(),
                         'smartctl not found: the fan follows the CPU temperature only\n')

    def test_smartctl_gone_between_calls(self):
        self.assertIsNone(thermal.smartctl_temp(os.path.join(self.tmp, 'gone'), '/dev/sda', 1))


if __name__ == '__main__':
    unittest.main()
