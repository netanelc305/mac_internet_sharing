from pathlib import Path

from mac_internet_sharing.linux_internet_sharing import get_apple_usb_ethernet_interfaces, get_lease


def add_device(root: Path, name: str, serial: str, interfaces: dict[str, tuple[str, str]],
               vendor: str = '05ac', product: str = 'iPhone') -> None:
    device = root / 'devices' / name
    device.mkdir(parents=True)
    (device / 'idVendor').write_text(f'{vendor}\n')
    (device / 'product').write_text(f'{product}\n')
    (device / 'serial').write_text(f'{serial}\n')
    for suffix, (driver, net) in interfaces.items():
        interface = device / f'{name}:{suffix}'
        (interface / 'net' / net).mkdir(parents=True)
        (root / 'drivers' / driver).mkdir(parents=True, exist_ok=True)
        (interface / 'driver').symlink_to(root / 'drivers' / driver)


def test_only_the_tethering_interface_is_used(tmp_path: Path) -> None:
    add_device(tmp_path, '1-1', 'BOTH', {'5.2': ('cdc_ncm', 'tether0'), '5.4': ('cdc_ncm', 'rsd0')})
    add_device(tmp_path, '1-2', 'HOTSPOT', {'4.2': ('ipheth', 'hotspot0')})
    add_device(tmp_path, '1-3', 'NO_NETWORK', {})
    add_device(tmp_path, '1-4', 'OTHER', {'1.2': ('cdc_ncm', 'modem0')}, vendor='0bdb')
    add_device(tmp_path, '1-5', 'KEYBOARD', {}, product='Magic Keyboard')
    assert get_apple_usb_ethernet_interfaces(tmp_path / 'devices') == {'BOTH': 'tether0'}


def test_latest_lease_is_used(tmp_path: Path) -> None:
    (tmp_path / 'dnsmasq-tether0.leases').write_text(
        '200 d6:fb:8e:8e:73:fc 10.42.0.147 phone 01:d6:fb:8e:8e:73:fc\n'
        '100 d6:fb:8e:8e:73:fd 10.42.0.20 old *\n')
    assert get_lease('tether0', tmp_path) == (200, 'phone', '10.42.0.147')
    assert get_lease('missing0', tmp_path) is None
