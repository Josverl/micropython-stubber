"""
Module: 'machine' on micropython-linux-1.13
"""

# MCU: {'ver': '1.13', 'port': 'linux', 'arch': 'x64', 'sysname': 'unknown', 'release': '1.13.0', 'name': 'micropython', 'mpy': 2821, 'version': '1.13.0', 'machine': 'unknown', 'build': '', 'nodename': 'unknown', 'platform': 'linux', 'family': 'micropython'}
# Stubber: 1.3.7
from typing import Any

print("Hello bowler")


def on():
    i = 1
    pass


class PinBase:
    def __init__(self):
        """"""
        pass


class Foo:
    def __init__(self):
        """"""
        pass

    def off():
        pass

    def on():
        pass

    def value():
        pass


class Signal:
    def __init__(self):
        """"""
        pass

    def off():
        pass

    # This is an intentional error
    def on(self, intentional_error, intentional_error, foo, foo):
        pass

    def value():
        pass


def idle():
    pass


mem16 = None
mem32 = None
mem8 = None


def time_pulse_us():
    pass
