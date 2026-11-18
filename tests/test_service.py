"""Tests of misc.read_conf() and the fan thread in fan.py.

Both modules import gpiod, which only the board has, so a stub stands in for
it. The functions tested here don't touch the hardware.
"""
import contextlib
import io
import os
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

from tests import REPO_DIR, sample_path

misc = fan = thermal = None


def setUpModule():
    global misc, fan, thermal
    sys.modules.setdefault('gpiod', types.ModuleType('gpiod'))
    # misc reads /etc/rockpi-penta.conf on import and prints a traceback
    # where there's none.
    with contextlib.redirect_stderr(io.StringIO()):
        import misc
    import fan
    import thermal


class ReadConfTest(unittest.TestCase):

    def read(self, text=None, path=None):
        if text is not None:
            tmp = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, tmp)
            path = os.path.join(tmp, 'rockpi-penta.conf')
            with open(path, 'w') as f:
                f.write(text)
        with contextlib.redirect_stderr(io.StringIO()) as err, \
                contextlib.redirect_stdout(io.StringIO()):
            conf = misc.read_conf(path)
        return conf, err.getvalue()

    def test_old_config_keeps_the_cpu_thresholds(self):
        conf, err = self.read(path=sample_path('old.conf'))
        self.assertEqual(err, '')  # the reset-everything branch didn't run
        self.assertEqual(conf['fan'], {'lv0': 45, 'lv1': 50, 'lv2': 55, 'lv3': 60,
                                       'hysteresis': 3})
        self.assertEqual(conf['fan-hdd'], {'lv0': 40, 'lv1': 45, 'lv2': 50, 'lv3': 55})
        self.assertEqual(conf['fan-ssd'], {'lv0': 50, 'lv1': 55, 'lv2': 60, 'lv3': 65})
        self.assertEqual(conf['oled']['timeout'], 10)

    def test_broken_new_key_keeps_the_cpu_thresholds(self):
        with open(sample_path('old.conf')) as f:
            text = f.read()
        conf, err = self.read(text + '\n[fan-hdd]\nlv0 = forty\n')
        self.assertEqual(err, '')
        self.assertEqual(conf['fan']['lv0'], 45)
        self.assertEqual(conf['fan-hdd']['lv0'], 40)

    def test_sample_config(self):
        conf, err = self.read(path=os.path.join(REPO_DIR, 'rockpi-penta', 'etc',
                                                'rockpi-penta.conf'))
        self.assertEqual(err, '')
        self.assertEqual(conf['fan'], {'lv0': 35, 'lv1': 40, 'lv2': 45, 'lv3': 50,
                                       'hysteresis': 3})
        self.assertEqual(conf['fan-hdd'], {'lv0': 40, 'lv1': 45, 'lv2': 50, 'lv3': 55})
        self.assertEqual(conf['fan-ssd'], {'lv0': 50, 'lv1': 55, 'lv2': 60, 'lv3': 65})

    def test_unreadable_config_still_has_the_disk_sections(self):
        conf, err = self.read('[fan]\nlv0 = 35\n')  # lv1 missing: all defaults
        self.assertIn('Traceback', err)
        self.assertEqual(conf['fan']['lv1'], 40)
        self.assertEqual(conf['fan']['hysteresis'], 3)
        self.assertEqual(conf['fan-hdd']['lv0'], 40)


class FanThreadTest(unittest.TestCase):

    def setUp(self):
        conf = {'fan': {'lv0': 35, 'lv1': 40, 'lv2': 45, 'lv3': 50, 'hysteresis': 3},
                'fan-hdd': {'lv0': 40, 'lv1': 45, 'lv2': 50, 'lv3': 55},
                'fan-ssd': {'lv0': 50, 'lv1': 55, 'lv2': 60, 'lv3': 65}}
        for patcher in (mock.patch.dict(misc.conf, conf),
                        mock.patch.object(fan, 'control', thermal.FanControl()),
                        mock.patch.object(fan, 'read_temp', return_value=30.0)):
            patcher.start()
            self.addCleanup(patcher.stop)
        misc.conf['run'].value = 1
        self.addCleanup(setattr, misc.conf['run'], 'value', 1)

    def poll(self):
        with contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            dc = fan.poll()
        return dc, out.getvalue(), err.getvalue()

    def test_hot_disk(self):
        with mock.patch.object(thermal, 'read_disk_temps',
                               return_value=[thermal.Reading('sda', 'HDD', 46)]):
            dc, out, _ = self.poll()
        self.assertEqual(dc, 0.5)
        self.assertEqual(out, 'fan 50%: sda (HDD) 46°C\n')

    def test_disk_error_leaves_the_cpu(self):
        fan.read_temp.return_value = 41.0
        with mock.patch.object(thermal, 'read_disk_temps', side_effect=RuntimeError('boom')):
            dc, out, err = self.poll()
        self.assertEqual(dc, 0.5)
        self.assertEqual(out, 'fan 50%: cpu 41°C\n')
        self.assertIn('RuntimeError: boom', err)

    def test_smartctl_missing(self):
        fan.read_temp.return_value = 36.0
        thermal._logged.clear()
        with mock.patch.object(thermal.shutil, 'which', return_value=None):
            dc, out, _ = self.poll()
        self.assertEqual(dc, 0.75)
        self.assertEqual(out, 'smartctl not found: the fan follows the CPU temperature only\n'
                              'fan 25%: cpu 36°C\n')

    def test_key_switches_the_fan_off_and_on(self):
        cache = {}
        disks = [thermal.Reading('sda', 'HDD', 46)]
        with mock.patch.object(thermal, 'read_disk_temps', return_value=disks) as read_disks, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(fan.get_dc(cache), 0.5)
            self.assertEqual(fan.get_dc(cache), 0.5)  # no new poll within a minute
            misc.fan_switch()
            self.assertEqual(fan.get_dc(cache), 0.999)
            self.assertEqual(fan.get_dc(cache), 0.999)
            misc.fan_switch()
            self.assertEqual(fan.get_dc(cache), 0.5)  # polled at once
        self.assertEqual(out.getvalue().splitlines(), [
            'fan 50%: sda (HDD) 46°C', 'fan off: switched off', 'fan 50%: sda (HDD) 46°C'])
        self.assertEqual(read_disks.call_count, 2)


class PwmTest(unittest.TestCase):
    """Pwm on a fake /sys/class/pwm."""

    def setUp(self):
        self.base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.base)
        os.mkdir(os.path.join(self.base, 'pwmchip0'))
        self.export = os.path.join(self.base, 'pwmchip0', 'export')
        open(self.export, 'w').close()

    def make(self, chip):
        with contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            pwm = fan.Pwm(chip, base=self.base)
        return pwm, out.getvalue() + err.getvalue()

    def test_exports_a_new_channel(self):
        pwm, log = self.make('0')
        with open(self.export) as f:
            self.assertEqual(f.read(), '0')
        self.assertEqual(pwm.filepath, os.path.join(self.base, 'pwmchip0', 'pwm0', ''))
        self.assertEqual(log, '')

    def test_channel_left_by_the_last_run_isnt_exported_again(self):
        # The kernel answers EBUSY to a second export; the service used to
        # log that as a traceback on every restart.
        os.mkdir(os.path.join(self.base, 'pwmchip0', 'pwm0'))
        pwm, log = self.make('pwmchip0')
        with open(self.export) as f:
            self.assertEqual(f.read(), '')
        self.assertEqual(log, '')
        pwm.period_us(40)
        with open(os.path.join(pwm.filepath, 'period')) as f:
            self.assertEqual(f.read(), '40000')

    def test_export_error_is_logged(self):
        shutil.rmtree(os.path.join(self.base, 'pwmchip0'))  # no such chip
        _, log = self.make('0')
        self.assertIn('Warning: init pwm error', log)


if __name__ == '__main__':
    unittest.main()
