"""Tests of the rockpi-penta service. Run from the repository root:

    python3 -m unittest

The service code lives in rockpi-penta/usr/bin/rockpi-penta/, which can't be
a package (the hyphen), so it goes on sys.path here.
"""
import os
import sys

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(TESTS_DIR)
SERVICE_DIR = os.path.join(REPO_DIR, 'rockpi-penta', 'usr', 'bin', 'rockpi-penta')
SAMPLES_DIR = os.path.join(TESTS_DIR, 'samples')

if SERVICE_DIR not in sys.path:
    sys.path.insert(0, SERVICE_DIR)


def sample_path(name):
    return os.path.join(SAMPLES_DIR, name)
