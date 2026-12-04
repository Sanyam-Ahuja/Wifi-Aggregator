#!/usr/bin/python3
"""Create the complete WARP aggregation setup, or restore the preceding connections."""
import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
from engine import BASE, STATE, bootstrap_dns_ready, run, start, status, stop
from traffic import traffic

MANIFEST = BASE / 'manager-state.json'
RECOVERY = STATE.with_name('recovery.json')
HEALTH_UNIT = 'warp-dual-health'
VIRTUAL = 'wlan-test'
PREFIX = 'WARP-Aggregate-'
UNAVAILABLE = ('unavailable', 'unmanaged')


def persist(state, path=MANIFEST):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(state, indent=2))
    temp.chmod(0o600)
    temp.replace(path)


def nm(*args, check=True, interactive=False, timeout=50):
    if interactive:
        result = subprocess.run(['nmcli', '--ask', *args], timeout=timeout)
        if check and result.returncode:
            raise RuntimeError('NetworkManager connection failed; original profiles are preserved')
        return ''
    return run('nmcli', *args, check=check, timeout=timeout)


def devices():
    result = []
    for line in nm('-t', '-f', 'DEVICE,TYPE,STATE', 'device').splitlines():
        name, kind, status = line.split(':', 2)
        path = Path('/sys/class/net') / name
        result.append({'name': name, 'kind': kind, 'state': status,
                       'usb': '/usb' in str((path / 'device').resolve()),
                       'phy': str((path / 'phy80211').resolve()) if (path / 'phy80211').exists() else None})
    return result


def current_uuid(interface):
    value = nm('-g', 'GENERAL.CON-UUID', 'device', 'show', interface, check=False)
    return value if value and value != '--' else None


def wifi_profiles():
    profiles = []
    for line in nm('-t', '--escape', 'no', '-f', 'UUID,TYPE,NAME', 'connection', 'show').splitlines():
        uuid, kind, name = line.split(':', 2)
        if kind == '802-11-wireless' and not name.startswith(PREFIX):
            profiles.append((uuid, name))
    return profiles


def choose_profile(interface, requested, recovering=False):
    profiles = wifi_profiles()
    if requested:
        match = next((uuid for uuid, name in profiles if requested in (uuid, name)), None)
        if match:
            return match
        if recovering:
            raise RuntimeError('The saved Wi-Fi profile for recovery no longer exists')
        # A new SSID: nmcli handles password entry securely in the terminal.
        nm('device', 'wifi', 'connect', requested, 'ifname', interface, interactive=True, timeout=75)
        return current_uuid(interface)
    preferred = current_uuid(interface)
    print('\nChoose the saved Wi-Fi connection to use for the Wi-Fi paths:')
    for index, (uuid, name) in enumerate(profiles, 1):
        print(f'  {index}. {name}' + (' (current)' if uuid == preferred else ''))
    print('  n. Connect to a new Wi-Fi network (password entered through nmcli)')
    answer = input('Number, or Enter to keep the current connection: ').strip()
    if not answer and preferred:
        return preferred
    if answer.lower() == 'n':
        return choose_profile(interface, input('Wi-Fi network name (SSID): ').strip())
    if answer.isdigit() and 1 <= int(answer) <= len(profiles):
        return profiles[int(answer) - 1][0]
    raise RuntimeError('No Wi-Fi connection selected')


def snapshot_interface(state, interface):
    if interface not in state['interfaces']:
        state['interfaces'][interface] = {'connection': current_uuid(interface)}
        persist(state)


def connect_wifi_clone(state, source_uuid, interface, role, metric, shared_bssid=None, interactive=True):
    snapshot_interface(state, interface)
    name = PREFIX + role + '-' + state['id']
    state['created_profiles'].append(name)
    persist(state)
    nm('connection', 'clone', source_uuid, name)
    nm('connection', 'modify', name,
       'connection.interface-name', interface, 'connection.autoconnect', 'no',
       '802-11-wireless.mac-address', '',
       '802-11-wireless.cloned-mac-address', 'preserve' if role in ('virtual', 'primary') else 'permanent',
       'ipv4.method', 'auto', 'ipv4.addresses', '', 'ipv4.gateway', '',
       'ipv4.never-default', 'no', 'ipv4.may-fail', 'no', 'ipv4.dhcp-client-id', 'mac', 'ipv4.route-metric', str(metric),
       'ipv6.method', 'auto', 'ipv6.addresses', '', 'ipv6.gateway', '',
       'ipv6.route-metric', str(metric))
    if shared_bssid:
        # Keep the second station on the primary station's current AP instead
        # of allowing independent roaming on their shared physical radio.
        nm('connection', 'modify', name, '802-11-wireless.bssid', shared_bssid,
           '802-11-wireless.powersave', '2')
    nm('--wait', '40', 'connection', 'up', name, 'ifname', interface, interactive=interactive, timeout=60)


def ensure_ipv4(interface):
    print(f'Checking IPv4 DHCP on {interface}...', flush=True)
    for _ in range(60):
        addresses = json.loads(run('ip', '-j', '-4', 'address', 'show', 'dev', interface))
        routes = json.loads(run('ip', '-j', '-4', 'route', 'show', 'default', 'dev', interface))
        if addresses and any(a.get('scope') == 'global' for a in addresses[0].get('addr_info', [])) and any('gateway' in r for r in routes):
            return
        time.sleep(0.5)
    raise RuntimeError(f'{interface} did not acquire an IPv4 address and gateway; check DHCP or reconnect its Wi-Fi profile')


def off():
    state = json.loads(MANIFEST.read_text()) if MANIFEST.exists() else None
    stop()
    if not state:
        print('WARP paths stopped. No complete-setup manifest to restore.')
        return
    unavailable_tethers = {device['name'] for device in devices()
                           if device['kind'] == 'ethernet' and device['usb'] and device['state'] in UNAVAILABLE}
    errors = []
    for interface, before in reversed(list(state['interfaces'].items())):
        if interface in unavailable_tethers or not (Path('/sys/class/net') / interface).exists():
            continue
        try:
            if interface == VIRTUAL and state.get('created_virtual'):
                nm('device', 'disconnect', interface, check=False)
                run('iw', 'dev', interface, 'del')
            elif before['connection']:
                # USB tethering profiles can disappear when the phone is unplugged.
                # Do not let an obsolete UUID block cleanup or the next On run.
                if nm('-g', 'connection.uuid', 'connection', 'show', before['connection'], check=False):
                    nm('--wait', '30', 'connection', 'up', before['connection'], 'ifname', interface)
                else:
                    print(f'{interface}: previous profile is gone; keeping the current connection.', flush=True)
            else:
                nm('device', 'disconnect', interface, check=False)
        except Exception as error:
            errors.append(f'{interface}: {error}')
    for profile in state['created_profiles']:
        nm('connection', 'delete', profile, check=False)
    if state.get('host_warp'):
        before = state['host_warp']
        run('warp-cli', '--accept-tos', 'mode', before['mode'], check=False)
        run('warp-cli', '--accept-tos', 'connect' if before['connected'] else 'disconnect', check=False)
    if not state.get('warp_service_was_active', True):
        run('systemctl', 'stop', 'warp-svc', check=False)
    state['stopped_at'] = time.time()
    (BASE / 'manager-last-state.json').write_text(json.dumps(state, indent=2))
    if errors:
        state['cleanup_errors'] = errors
        persist(state)
        raise RuntimeError('Tunnels stopped, but some connections need attention: ' + '; '.join(errors))
    MANIFEST.unlink()
    print('Aggregation off. Script-created virtual adapter and profiles removed; prior physical connections and host WARP state restored.')


def stop_health_timer():
    RECOVERY.unlink(missing_ok=True)
    run('systemctl', 'stop', f'{HEALTH_UNIT}.timer', check=False)


def start_health_timer(options, mode, profile, usb_profile):
    RECOVERY.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    persist({'mode': mode, 'wifi': profile, 'usb_wifi': usb_profile,
             'primary': options.primary, 'phone_interface': options.phone_interface}, RECOVERY)
    try:
        run('systemd-run', '--quiet', '--collect', f'--unit={HEALTH_UNIT}',
            '--on-calendar=*:0/1', '--timer-property=AccuracySec=1s', '--property=Type=oneshot',
            '--property=TimeoutStartSec=infinity', '/usr/bin/python3', BASE / 'manager.py', 'health')
    except Exception:
        RECOVERY.unlink(missing_ok=True)
        raise


def verify_path(lane, interface, timeout=15, retry=False):
    retry_args = ('--retry', '1', '--retry-delay', '1', '--retry-all-errors') if retry else ()
    trace = run('curl', '-4', '--noproxy', '*', '--interface', f'wdxh-{lane}',
                '--max-time', str(timeout), *retry_args, '-fsS',
                'https://www.cloudflare.com/cdn-cgi/trace')
    if 'warp=on' not in trace.splitlines():
        raise RuntimeError(f'Path {lane} via {interface} did not pass WARP verification')


def check_health():
    if not MANIFEST.exists() or not STATE.exists():
        raise RuntimeError('Aggregation is down')
    state = json.loads(MANIFEST.read_text())
    engine_state = json.loads(STATE.read_text())
    if not state.get('ready_at') or not engine_state.get('traffic'):
        raise RuntimeError('Aggregation setup is incomplete')

    specs = state['specs']
    routes = json.loads(run('ip', '-j', '-4', 'route', 'show', 'table', '40103', 'default'))
    expected = {(f'wdxh-{lane}', f'{prefix}.2') for lane, _, prefix, *_ in specs}
    active = {(hop.get('dev'), hop.get('gateway')) for route in routes for hop in route.get('nexthops', [])}
    rules = json.loads(run('ip', '-j', '-4', 'rule'))
    if expected != active or not any(rule.get('priority') == 1150 and str(rule.get('table')) == '40103'
                                    for rule in rules):
        raise RuntimeError('Aggregation routes or policy rule are missing')
    if not any(bootstrap_dns_ready() for _ in range(2)):
        raise RuntimeError('Host WARP DNS did not answer')
    for lane, interface, *_ in specs:
        if not (Path('/sys/class/net') / interface).exists():
            raise RuntimeError(f'Path {lane} device {interface} disappeared')
        run('systemctl', 'is-active', '--quiet', f'warp-dual-{lane}.service')
        try:
            verify_path(lane, interface, timeout=8, retry=True)
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            raise RuntimeError(f'Path {lane} via {interface} failed its health check: {error}') from error


def recover_if_needed():
    if not RECOVERY.exists():
        return
    options = argparse.Namespace(**json.loads(RECOVERY.read_text()))
    try:
        check_health()
    except (RuntimeError, subprocess.TimeoutExpired) as error:
        print(f'Aggregation health check failed. Rebuilding: {error}', flush=True)
        on(options, recovering=True)


def on(options, recovering=False):
    found = devices()
    internal = [d for d in found if d['kind'] == 'wifi' and not d['usb'] and d['name'] != VIRTUAL]
    usb_wifi = [d for d in found if d['kind'] == 'wifi' and d['usb']]
    phones = [d for d in found if d['kind'] == 'ethernet' and d['usb']
              and d['state'] not in UNAVAILABLE]
    if not internal:
        raise RuntimeError('No internal Wi-Fi adapter detected')
    primary = options.primary or next((d['name'] for d in internal if d['state'] == 'connected'), internal[0]['name'])
    mode = options.mode
    if mode is None:
        print('WARP aggregation:\n  2. Two Wi-Fi identities on the internal adapter\n  3. Internal adapter + virtual identity + USB Wi-Fi\n  phone. Internal pair + USB tethering (+ USB Wi-Fi when present)\n  auto. All supported available paths (up to four)')
        mode = input('Mode [auto]: ').strip() or 'auto'
    if mode not in ('2', '3', 'phone', 'auto'):
        raise RuntimeError('Choose mode 2, 3, phone or auto')
    if mode == '3' and not usb_wifi and not recovering:
        raise RuntimeError('USB Wi-Fi adapter not found. Use --mode 2, or plug in the dongle.')
    if mode == 'phone' and not phones and not recovering:
        raise RuntimeError('No USB tethering interface found. Connect the phone and enable USB tethering. The existing setup was not changed.')
    phone = next((d['name'] for d in phones if not options.phone_interface
                  or d['name'] == options.phone_interface), None)
    if not phone and phones and options.phone_interface and mode in ('phone', 'auto') and not recovering:
        raise RuntimeError('Requested phone interface is not a detected USB Ethernet device')
    # Check hardware before replacing a working configuration.
    if not recovering:
        stop_health_timer()
    if MANIFEST.exists():
        off()
    elif STATE.exists():
        stop()
    state = {'id': secrets.token_hex(4), 'started_at': time.time(), 'mode': mode,
             'interfaces': {}, 'created_profiles': [], 'created_virtual': False,
             'warp_service_was_active': run('systemctl', 'is-active', 'warp-svc', check=False) == 'active',
             'automatic_rollback': False}
    persist(state)
    try:
        snapshot_interface(state, primary)
        if (Path('/sys/class/net') / VIRTUAL).exists():
            snapshot_interface(state, VIRTUAL)
            nm('device', 'disconnect', VIRTUAL, check=False)
        profile = choose_profile(primary, options.wifi, recovering=recovering)
        if not profile:
            raise RuntimeError('Could not select a Wi-Fi connection')
        usb_profile = options.usb_wifi
        if usb_wifi and mode in ('3', 'phone', 'auto'):
            if usb_profile:
                usb_profile = next((u for u, n in wifi_profiles() if usb_profile in (u, n)), None)
                if not usb_profile:
                    raise RuntimeError('USB Wi-Fi profile not found; pass a saved profile name with --usb-wifi')
        if not recovering:
            start_health_timer(options, mode, profile, usb_profile)
        bound = nm('-g', 'connection.interface-name', 'connection', 'show', profile)
        if bound and bound != '--' and bound != primary:
            connect_wifi_clone(state, profile, primary, 'primary', 100, interactive=not recovering)
        else:
            nm('--wait', '40', 'connection', 'up', profile, 'ifname', primary,
               interactive=not recovering, timeout=60)
        if not (Path('/sys/class/net') / VIRTUAL).exists():
            state['created_virtual'] = True
            state['interfaces'][VIRTUAL] = {'connection': None}
            persist(state)
            run('iw', 'dev', primary, 'interface', 'add', VIRTUAL, 'type', 'managed')
            nm('device', 'set', VIRTUAL, 'managed', 'no')
            run('ip', 'link', 'set', 'dev', VIRTUAL, 'down')
            address = bytearray(secrets.token_bytes(6)); address[0] = (address[0] | 2) & 254
            run('ip', 'link', 'set', 'dev', VIRTUAL, 'address', ':'.join(f'{b:02x}' for b in address))
        nm('device', 'set', VIRTUAL, 'managed', 'yes')
        primary_link = run('iw', 'dev', primary, 'link')
        shared_bssid = next((line.split()[2] for line in primary_link.splitlines()
                             if line.strip().startswith('Connected to ')), None)
        if not shared_bssid:
            raise RuntimeError('Primary Wi-Fi lost association before virtual station setup')
        connect_wifi_clone(state, profile, VIRTUAL, 'virtual', 500,
                           shared_bssid=shared_bssid, interactive=not recovering)
        specs = [('a', primary, '10.203.41', 40101, 1101), ('b', VIRTUAL, '10.203.42', 40102, 1102)]
        if usb_wifi and mode in ('3', 'phone', 'auto'):
            interface = usb_wifi[0]['name']
            connect_wifi_clone(state, usb_profile or profile, interface, 'usb-wifi', 600,
                               interactive=not recovering)
            specs.append(('c', interface, '10.203.43', 40104, 1103))
        if phone and mode in ('phone', 'auto'):
            interface = phone
            snapshot_interface(state, interface)
            name = PREFIX + 'phone-' + state['id']
            state['created_profiles'].append(name); persist(state)
            nm('connection', 'add', 'type', 'ethernet', 'ifname', interface, 'con-name', name,
               'connection.autoconnect', 'no', 'ipv4.method', 'auto', 'ipv4.may-fail', 'no', 'ipv4.route-metric', '700')
            nm('--wait', '40', 'connection', 'up', name, 'ifname', interface, timeout=50)
            index = len(specs)
            specs.append(('abcd'[index], interface, f'10.203.{41 + index}', 40104 if index == 2 else 40105, 1101 + index))
        for _, interface, *_ in specs:
            ensure_ipv4(interface)
        run('systemctl', 'start', 'warp-svc')
        settings = json.loads(run('warp-cli', '--accept-tos', '--json', 'settings'))['settings']
        state['host_warp'] = {'mode': settings['operation_mode'],
                              'connected': 'Connected' in run('warp-cli', '--accept-tos', 'status')}
        state['specs'] = specs; persist(state)
        run('warp-cli', '--accept-tos', 'mode', 'doh')
        run('warp-cli', '--accept-tos', 'connect')
        print(f'Building {len(specs)} isolated WARP paths; details: {BASE / "last-on.log"}', flush=True)
        with (BASE / 'last-on.log').open('w') as log, contextlib.redirect_stdout(log):
            start('h2-only', specs=specs)
            traffic()
        # Verify forwarded device traffic, rather than only the daemon's status.
        for lane, interface, *_ in specs:
            verify_path(lane, interface)
            print(f'VERIFIED {lane}: {interface}, warp=on', flush=True)
        state['ready_at'] = time.time(); persist(state)
        print(f'Aggregation ON: {len(specs)} paths, HTTPS traffic + DNS. No automatic rollback. Motrix jobs were not resumed or changed.', flush=True)
    except BaseException:
        off()
        raise


if __name__ == '__main__':
    if os.geteuid() != 0:
        sys.exit('Use warp-on.sh / warp-off.sh; they request sudo when necessary.')
    if BASE.stat().st_uid != 0:
        sys.exit('Run install.sh first; the privileged backend must be installed in a root-owned directory.')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['on', 'off', 'status', 'health'])
    parser.add_argument('--mode', choices=['2', '3', 'phone', 'auto'])
    parser.add_argument('--wifi', help='Saved connection name/UUID, or a new SSID')
    parser.add_argument('--usb-wifi', help='Different saved connection for the USB Wi-Fi adapter')
    parser.add_argument('--primary', help='Override internal Wi-Fi device detection')
    parser.add_argument('--phone-interface', help='Override USB tethering device detection')
    options = parser.parse_args()
    BASE.mkdir(mode=0o755, exist_ok=True)
    with (BASE / 'manager.lock').open('w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if options.action == 'health':
                sys.exit(0)
            sys.exit('Another aggregation On/Off operation is already running.')
        try:
            if options.action == 'on':
                on(options)
            elif options.action == 'off':
                stop_health_timer()
                off()
            elif options.action == 'health':
                recover_if_needed()
            else:
                status()
        except KeyboardInterrupt:
            sys.exit('Cancelled.')
        except Exception as error:
            sys.exit(f'Error: {error}')
