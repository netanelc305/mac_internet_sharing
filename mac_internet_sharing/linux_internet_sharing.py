import functools
import logging
import os
import shutil
import time
from pathlib import Path
from typing import Any, Callable, NamedTuple, Optional

from plumbum import CommandNotFound, ProcessExecutionError, local
from rich.table import Table

from mac_internet_sharing.common import IDEVICES, POLL_INTERVAL, SharingState, console
from mac_internet_sharing.exceptions import AccessDeniedError, MissingDependencyError, NetworkManagerError, \
    NotConfiguredError

USB_DEVICES = Path('/sys/bus/usb/devices')
NETWORK_INTERFACES = Path('/sys/class/net')
LEASES = Path('/var/lib/NetworkManager')
APPLE_VENDOR_ID = '05ac'
NCM_DRIVER = 'cdc_ncm'
SBIN_PATH = '/usr/sbin:/usr/bin:/sbin:/bin'

# One NetworkManager profile per device, named after its udid
PROFILE_PREFIX = 'misha-'
ACTIVATION_TIMEOUT = 15
RECONNECT_TIMEOUT = 5
LEASE_TIMEOUT = 15

logger = logging.getLogger(__name__)


class Lease(NamedTuple):
    expiry: int
    name: str
    ip_address: str


def nmcli(*args: str) -> str:
    """ Run `nmcli` and return its output. """
    try:
        return local['nmcli'](*args)
    except CommandNotFound:
        raise MissingDependencyError('NetworkManager (nmcli)')
    except ProcessExecutionError as e:
        raise NetworkManagerError(e.stderr.strip())


def verify_root() -> None:
    if os.geteuid() != 0:
        raise AccessDeniedError()


def read_attribute(path: Path) -> Optional[str]:
    """ Read a sysfs attribute, or return None if the device lacks it or was just unplugged. """
    try:
        return path.read_text().strip()
    except OSError:
        return None


@functools.lru_cache(maxsize=None)
def warn_no_tethering_interface(udid: str) -> None:
    """ Explain, once per device, why a connected device cannot be shared with. """
    logger.warning(f'{udid} has no tethering interface yet. If this persists, set USBMUXD_DEFAULT_DEVICE_MODE=3 for '
                   f'usbmuxd, replug the device and make sure the {NCM_DRIVER} kernel module is available')


def get_apple_usb_ethernet_interfaces(usb_devices: Path = USB_DEVICES) -> dict[str, str]:
    """ Return the tethering interface of each connected device, by udid. """
    interfaces = {}
    for device in sorted(usb_devices.glob('*')):
        udid = read_attribute(device / 'serial')
        if read_attribute(device / 'idVendor') != APPLE_VENDOR_ID or udid is None or \
                read_attribute(device / 'product') not in IDEVICES:
            continue
        # USB interface 2 is the tethering one, while 4 is the RSD interface. In other USB modes interface 2 may be
        # the device's own hotspot, which is handled by the `ipheth` driver.
        for net in device.glob('*:*.2/net/*'):
            if (net.parent.parent / 'driver').resolve().name == NCM_DRIVER:
                interfaces[udid] = net.name
        if udid not in interfaces:
            warn_no_tethering_interface(udid)
    return interfaces


def get_configured_devices() -> list[str]:
    """ Return the udids which have a sharing profile. """
    names = nmcli('-g', 'NAME', 'connection', 'show').splitlines()
    return [name[len(PROFILE_PREFIX):] for name in names if name.startswith(PROFILE_PREFIX)]


def get_shared_devices() -> dict[str, str]:
    """ Return the interface of each device internet is currently shared with, by udid. """
    shared = {}
    for line in nmcli('-g', 'NAME,DEVICE', 'connection', 'show', '--active').splitlines():
        name, _, interface = line.rpartition(':')
        if name.startswith(PROFILE_PREFIX):
            shared[name[len(PROFILE_PREFIX):]] = interface
    return shared


def get_lease(interface: str, leases: Path = LEASES) -> Optional[Lease]:
    """ Return the most recent lease given to the device behind the interface, or None if unknown. """
    try:
        lines = (leases / f'dnsmasq-{interface}.leases').read_text().splitlines()
    except OSError:
        # No lease was given yet, or not running as root
        return None
    # <expiry> <mac> <ip> <name or *> <client id>
    entries = [line.split() for line in lines if len(line.split()) == 5]
    return max((Lease(int(expiry), '' if name == '*' else name, ip) for expiry, _, ip, name, _ in entries), default=None)


def verify_bridge() -> None:
    """ Print the sharing status. """
    shared = get_shared_devices()
    if not shared:
        logger.info('Internet sharing OFF')
        return
    members = Table()
    for column in ('UDID', 'Interface', 'Name', 'IP'):
        members.add_column(column)
    for udid, interface in shared.items():
        lease = get_lease(interface)
        members.add_row(udid, interface, lease.name if lease else '', lease.ip_address if lease else '')
    logger.info('Internet sharing ON')
    console.print(members)


def wait_for(condition: Callable[[], bool], timeout: float) -> bool:
    """ Wait for the condition to become true. Return whether it did. """
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_INTERVAL)
    return True


def reconnect(udid: str, interface: str) -> None:
    """
    Make the device see its network cable as replugged, by rebinding the driver of its tethering interface.

    A device which once lost its address is slow to ask for another as long as its link stays up.
    """
    usb_interface = (NETWORK_INTERFACES / interface / 'device').resolve()
    driver = (usb_interface / 'driver').resolve()
    (driver / 'unbind').write_text(usb_interface.name)
    (driver / 'bind').write_text(usb_interface.name)
    # The interface is created under a temporary name
    wait_for(lambda: get_apple_usb_ethernet_interfaces().get(udid) == interface, RECONNECT_TIMEOUT)


def share(udid: str, interface: str) -> None:
    """ Activate the profile of the device and wait for it to get an address. """
    previous_lease = get_lease(interface)
    try:
        reconnect(udid, interface)
        nmcli('--wait', str(ACTIVATION_TIMEOUT), 'connection', 'up', PROFILE_PREFIX + udid)
    except (NetworkManagerError, OSError) as e:
        # e.g. unplugged meanwhile
        logger.error(f'Failed sharing with {udid}: {e}')
        return
    # NetworkManager keeps the leases of previous activations
    if not wait_for(lambda: get_lease(interface) not in (None, previous_lease), LEASE_TIMEOUT):
        logger.warning(f'{udid} did not ask for an address within {LEASE_TIMEOUT}s')


def configure(_network_service: Any, members: list[str]) -> None:
    """ Keep a sharing profile for exactly the devices behind the given interfaces. """
    verify_root()
    udids = {udid: interface for udid, interface in get_apple_usb_ethernet_interfaces().items()
             if interface in members}
    configured = get_configured_devices()
    for udid in configured:
        if udid not in udids:
            nmcli('connection', 'delete', PROFILE_PREFIX + udid)
    for udid, interface in udids.items():
        if udid not in configured:
            # Outrank the profile NetworkManager creates by itself for new wired interfaces
            nmcli('connection', 'add', 'type', 'ethernet', 'con-name', PROFILE_PREFIX + udid, 'ifname', interface,
                  'ipv4.method', 'shared', 'ipv6.method', 'disabled',
                  'connection.autoconnect', 'no', 'connection.autoconnect-priority', '100')


def set_sharing_state(state: SharingState) -> None:
    """ Turn sharing on or off for the configured devices. """
    verify_root()
    configured = get_configured_devices()
    shared = get_shared_devices()
    if state == SharingState.TOGGLE:
        state = SharingState.OFF if shared else SharingState.ON

    if state == SharingState.OFF:
        for udid in configured:
            nmcli('connection', 'modify', PROFILE_PREFIX + udid, 'connection.autoconnect', 'no')
        for udid in shared:
            nmcli('connection', 'down', PROFILE_PREFIX + udid)
        verify_bridge()
        return

    if not configured:
        raise NotConfiguredError()
    if shutil.which('dnsmasq', path=SBIN_PATH) is None:
        # Required by NetworkManager for sharing
        raise MissingDependencyError('dnsmasq')
    interfaces = get_apple_usb_ethernet_interfaces()
    for udid in configured:
        # The interface is named after the USB port, which may have changed
        ifname = ['connection.interface-name', interfaces[udid]] if udid in interfaces else []
        nmcli('connection', 'modify', PROFILE_PREFIX + udid, 'connection.autoconnect', 'yes', *ifname)
        if udid in interfaces and shared.get(udid) != interfaces[udid]:
            share(udid, interfaces[udid])
    verify_bridge()


def update_sharing_devices(devices: list[str]) -> None:
    """ Share with exactly the devices behind the given interfaces. """
    configure(None, devices)
    if devices:
        set_sharing_state(SharingState.ON)
