#!/usr/bin/env python3
import os.path
import time
import traceback
import threading

import gpiod

import misc
import thermal

pin = None
control = thermal.FanControl()


class Pwm:
    def __init__(self, chip, base='/sys/class/pwm'):
        self.period_value = None
        try:
            int(chip)
            chip = f'pwmchip{chip}'
        except ValueError:
            pass
        self.filepath = os.path.join(base, chip, 'pwm0', '')
        # The channel stays exported after the service stops, and exporting
        # it again fails with EBUSY. Export only when it isn't there yet.
        if os.path.isdir(self.filepath):
            return
        try:
            with open(os.path.join(base, chip, 'export'), 'w') as f:
                f.write('0')
        except OSError:
            print("Warning: init pwm error")
            traceback.print_exc()

    def period(self, ns: int):
        self.period_value = ns
        with open(os.path.join(self.filepath, 'period'), 'w') as f:
            f.write(str(ns))

    def period_us(self, us: int):
        self.period(us * 1000)

    def enable(self, t: bool):
        with open(os.path.join(self.filepath, 'enable'), 'w') as f:
            f.write(f"{int(t)}")

    def write(self, duty: float):
        assert self.period_value, "The Period is not set."
        with open(os.path.join(self.filepath, 'duty_cycle'), 'w') as f:
            f.write(f"{int(self.period_value * duty)}")


class Gpio:

    def tr(self):
        while True:
            self.line.set_value(1)
            time.sleep(self.value[0])
            self.line.set_value(0)
            time.sleep(self.value[1])

    def __init__(self, period_s):
        self.line = gpiod.Chip(os.environ['FAN_CHIP']).get_line(int(os.environ['FAN_LINE']))
        self.line.request(consumer='fan', type=gpiod.LINE_REQ_DIR_OUT)
        self.value = [period_s / 2, period_s / 2]
        self.period_s = period_s
        self.thread = threading.Thread(target=self.tr, daemon=True)
        self.thread.start()

    def write(self, duty):
        self.value[1] = duty * self.period_s
        self.value[0] = self.period_s - self.value[1]


def read_temp():
    with open('/sys/class/thermal/thermal_zone0/temp') as f:
        t = int(f.read().strip()) / 1000.0
    return t


def poll():
    """Read the temperatures, set the fan level and return its duty cycle."""
    cpu = thermal.Reading('cpu', 'CPU', read_temp())
    try:
        line = control.update([cpu] + thermal.read_disk_temps(), misc.conf)
    except Exception:
        # Trouble with the disks must not stop the fan: go by the CPU alone.
        traceback.print_exc()
        line = control.update([cpu], misc.conf)
    if line:
        print(line, flush=True)
    return control.dc


def get_dc(cache={}):
    if misc.conf['run'].value == 0:
        if cache.get('on', True):
            print('fan off: switched off', flush=True)
            control.reset()       # log the speed again once switched back on
            cache['time'] = None  # and poll at once then
        cache['on'] = False
        return 0.999
    cache['on'] = True

    now = time.monotonic()
    if cache.get('time') is None or now - cache['time'] > 60:
        cache['time'] = now
        cache['dc'] = poll()

    return cache['dc']


def change_dc(dc, cache={}):
    if dc != cache.get('dc'):
        cache['dc'] = dc
        pin.write(dc)


def running():
    global pin
    if os.environ['HARDWARE_PWM'] == '1':
        chip = os.environ['PWMCHIP']
        pin = Pwm(chip)
        pin.period_us(40)
        pin.enable(True)
    else:
        pin = Gpio(0.01)
    while True:
        change_dc(get_dc())
        time.sleep(1)


if __name__ == '__main__':
    running()
