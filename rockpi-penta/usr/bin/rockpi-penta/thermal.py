#!/usr/bin/env python3
"""Fan speed from the CPU and disk temperatures.

Every source (the CPU and each disk that is awake) asks for a fan level by its
own thresholds, and the fan runs at the highest level asked for.

Nothing here touches the HAT (no gpiod, no board environment), so the logic
can be tested anywhere: python3 -m unittest
"""
import configparser
import json
import os
import shutil
import subprocess
from collections import namedtuple

# Fan levels: 0 is off, 1-4 are 25%, 50%, 75% and 100%. The PWM duty cycle is
# inverted: 0 is full speed, 0.999 is off.
LEVEL_DC = (0.999, 0.75, 0.5, 0.25, 0)
THRESHOLDS = ('lv0', 'lv1', 'lv2', 'lv3')

# The config section with the thresholds of each kind of source. [fan] keeps
# its old meaning, the CPU thresholds.
SECTION = {'CPU': 'fan', 'HDD': 'fan-hdd', 'SSD': 'fan-ssd'}
DEFAULT_LEVELS = {
    'fan-hdd': {'lv0': 40, 'lv1': 45, 'lv2': 50, 'lv3': 55},
    'fan-ssd': {'lv0': 50, 'lv1': 55, 'lv2': 60, 'lv3': 65},
}
DEFAULT_HYSTERESIS = 3

SMARTCTL_TIMEOUT = 10  # seconds
# smartctl exits with this status when the disk sleeps, and skips the disk
# without waking it (-n standby,3). The default status, 2, is also what it
# returns for a device it can't open. smartctl(8) suggests 3 as a unique
# status: it is FAILCMD|FAILDEV, and smartctl returns each of those alone.
STANDBY_EXIT = 3
ASLEEP = 'asleep'  # parse_smartctl() result for a sleeping disk

_logged = set()


class Reading(namedtuple('Reading', 'name kind temp')):
    """A temperature source: its name ('cpu', 'sda'), kind ('CPU', 'HDD',
    'SSD') and temperature in °C, None for a sleeping disk."""
    __slots__ = ()

    @property
    def asleep(self):
        return self.temp is None

    def __str__(self):
        name = self.name if self.kind == 'CPU' else f'{self.name} ({self.kind})'
        if self.asleep:
            return f'{name} asleep'
        return f'{name} {round(self.temp, 1):g}°C'


def log_once(msg):
    if msg not in _logged:
        _logged.add(msg)
        print(msg, flush=True)


# Config

def read_conf(cfg):
    """Read the keys newer than the rest of the config from ConfigParser cfg:
    [fan-hdd], [fan-ssd] and [fan] hysteresis.

    Returns {section: {key: value}} to merge into misc.conf. A missing or
    broken key falls back to its default on its own and never raises: an old
    config must not lose the CPU thresholds the user set (misc.read_conf()
    resets everything to the defaults on any exception).
    """
    conf = {section: {lv: _getfloat(cfg, section, lv, default)
                      for lv, default in levels.items()}
            for section, levels in DEFAULT_LEVELS.items()}
    hysteresis = _getfloat(cfg, 'fan', 'hysteresis', DEFAULT_HYSTERESIS)
    conf['fan'] = {'hysteresis': max(hysteresis, 0)}
    return conf


def _getfloat(cfg, section, key, default):
    try:
        return cfg.getfloat(section, key, fallback=default)
    except (ValueError, configparser.Error):
        print(f'rockpi-penta.conf: bad value for [{section}] {key}, using {default}',
              flush=True)
        return default


# Fan levels

def raw_level(temp, thresholds):
    """The fan level temp asks for by thresholds ({'lv0': .., 'lv3': ..}),
    without hysteresis."""
    level = 0
    for i, lv in enumerate(THRESHOLDS):
        if temp >= thresholds[lv]:
            level = i + 1
    return level


def next_level(temp, thresholds, prev, hysteresis):
    """The fan level temp asks for when the same source asked for prev last
    time. The level rises as soon as temp reaches a threshold, but falls a step
    only once temp is hysteresis degrees below the threshold of that step."""
    level = raw_level(temp, thresholds)
    if level >= prev:
        return level
    level = prev
    while level > 0:
        threshold = thresholds[THRESHOLDS[level - 1]]
        if temp >= threshold or threshold - temp < hysteresis:
            break
        level -= 1
    return level


class FanControl:
    """Fan level from the temperature sources, polled again and again."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.levels = {}    # source name -> the level it asked for last time
        self.level = None   # the fan level, None until the next poll logs it
        self.source = None  # the Reading that set the level

    def update(self, readings, conf):
        """Take the Readings of a poll and set the fan level by the
        thresholds in conf (misc.conf). Returns the log line if the fan speed
        changed, None otherwise."""
        hysteresis = conf['fan'].get('hysteresis', DEFAULT_HYSTERESIS)
        prev_name = self.source.name if self.source else None
        levels = {}
        best = None
        for r in readings:
            if r.asleep:
                continue
            level = next_level(r.temp, conf[SECTION[r.kind]],
                               self.levels.get(r.name, 0), hysteresis)
            levels[r.name] = level
            # On a tie keep the source named last time, so the log line tells
            # what changed: 'fan 25%: sda (HDD) 41°C' when sda cooled down.
            if (best is None or level > levels[best.name]
                    or (level == levels[best.name] and r.name == prev_name)):
                best = r
        # A source missing from this poll (asleep, unplugged, unreadable)
        # drops its demand at once, without hysteresis, and starts from
        # scratch when it is back.
        self.levels = levels
        level = levels[best.name] if best else 0
        changed = level != self.level
        self.level, self.source = level, best
        return self.describe() if changed else None

    def describe(self):
        speed = f'fan {self.level * 25}%' if self.level else 'fan off'
        return f'{speed}: {self.source}' if self.source else speed

    @property
    def dc(self):
        return LEVEL_DC[self.level or 0]


# Disk temperatures

def read_disk_temps(sys_block='/sys/block', smartctl=None, timeout=SMARTCTL_TIMEOUT):
    """Return a Reading for every sd* disk, sorted by name.

    The temperature comes from smartctl, which doesn't wake a sleeping disk:
    a sleeping disk is listed with temp None. A disk that gives no temperature
    (a USB bridge without SMART, an error, a timeout) is left out. Without
    smartctl the list is empty, which is logged once.
    """
    smartctl = smartctl or shutil.which('smartctl')
    if not smartctl:
        log_once('smartctl not found: the fan follows the CPU temperature only')
        return []
    readings = []
    # Listed on every poll: disks come and go.
    for name in sorted(os.listdir(sys_block)):
        if not name.startswith('sd'):
            continue
        kind = disk_kind(os.path.join(sys_block, name))
        if kind is None:
            continue
        temp = smartctl_temp(smartctl, '/dev/' + name, timeout)
        if temp == ASLEEP:
            readings.append(Reading(name, kind, None))
        elif temp is not None:
            readings.append(Reading(name, kind, temp))
    return readings


def disk_kind(path):
    """'HDD' or 'SSD' for the disk at /sys/block/<name>, None if unknown."""
    try:
        with open(os.path.join(path, 'queue', 'rotational')) as f:
            rotational = f.read().strip()
    except OSError:
        return None
    return {'1': 'HDD', '0': 'SSD'}.get(rotational)


def smartctl_temp(smartctl, device, timeout):
    """The temperature of device, ASLEEP, or None if smartctl gave none."""
    # Only -A: a check on the board showed that it doesn't wake a sleeping
    # disk and doesn't keep hd-idle from putting it to sleep. Options that
    # read more (-a, -x, -i, -l) haven't been checked.
    cmd = [smartctl, '-n', f'standby,{STANDBY_EXIT}', '-j', '-A', device]
    try:
        status, output = run(cmd, timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return parse_smartctl(status, output)


def parse_smartctl(status, output):
    """Parse the exit status and the output of smartctl -n standby,3 -j -A.

    Returns the temperature, ASLEEP or None. The temperature is read from
    temperature.current, which smartctl fills from whichever attribute the
    disk keeps it in (194 on Seagate, only 190 on the Samsung 870 EVO).
    """
    if status == STANDBY_EXIT:
        return ASLEEP
    try:
        temp = json.loads(output)['temperature']['current']
    except (ValueError, TypeError, KeyError):
        return None
    # smartctl reports only 0 < t < 128 itself; anything else is junk.
    if isinstance(temp, bool) or not isinstance(temp, (int, float)) or not 0 < temp < 128:
        return None
    return temp


def run(cmd, timeout):
    """Run cmd and return (exit status, stdout). On timeout kill it and raise
    subprocess.TimeoutExpired, without hanging on a process stuck in the
    kernel (a USB disk going away), as subprocess.run() would."""
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL)
    try:
        output, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        try:
            p.communicate(timeout=1)
        except subprocess.TimeoutExpired:
            pass  # subprocess reaps it once it dies
        raise
    return p.returncode, output
