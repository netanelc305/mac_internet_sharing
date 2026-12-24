from enum import Enum

from rich.console import Console

IDEVICES = ['iPhone', 'iPad']

POLL_INTERVAL = 0.2

console = Console()


class SharingState(Enum):
    ON = 'ON'
    OFF = 'OFF'
    TOGGLE = 'TOGGLE'
