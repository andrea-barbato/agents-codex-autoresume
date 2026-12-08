"""Per-user background service: systemd --user on Linux, a launchd agent on macOS.

`name` is the systemd unit name (e.g. codex-telegram-123.service); on macOS the launchd label is
`local.<name without .service>`, with its plist in ~/Library/LaunchAgents and logs in ~/Library/Logs.
"""
import os
from pathlib import Path
import plistlib
import subprocess
import sys


class ServiceError(Exception):
    pass


def is_macos():
    return sys.platform == 'darwin'


def _run(argv, check=True, env=None):
    result = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30)
    if check and result.returncode:
        # Never echo command output: it is not needed and keeps logs free of local details.
        raise ServiceError(f'{Path(argv[0]).name} {argv[1] if len(argv) > 1 else ""} failed (exit={result.returncode})')
    return result


# --- Linux: systemd --user ---

def _systemctl(*args, check=True):
    environ = os.environ.copy()
    runtime = f'/run/user/{os.getuid()}'
    environ.setdefault('XDG_RUNTIME_DIR', runtime)
    environ.setdefault('DBUS_SESSION_BUS_ADDRESS', f'unix:path={runtime}/bus')
    return _run(['systemctl', '--user', *args], check=check, env=environ)


def _unit_quote(value):
    # ExecStart is parsed by systemd, not a shell: neutralize specifiers and variable expansion.
    return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%').replace('$', '$$') + '"'


def systemd_unit(description, command, limits='', path=None):
    environment = f'Environment={_unit_quote("PATH=" + path)}\n' if path else ''
    return ('[Unit]\n'
            f'Description={description}\nAfter=network-online.target\n\n'
            '[Service]\nType=simple\n'
            f'ExecStart={" ".join(_unit_quote(v) for v in command)}\n{environment}'
            f'Restart=on-failure\nRestartSec=10\nUMask=0077\n{limits}'
            'StandardOutput=journal\nStandardError=journal\n\n'
            '[Install]\nWantedBy=default.target\n')


# --- macOS: launchd agent ---

def label(name):
    return 'local.' + name.removesuffix('.service')


def plist_path(name):
    return Path.home() / 'Library/LaunchAgents' / (label(name) + '.plist')


def launchd_plist(name, command, path=None):
    logs = Path.home() / 'Library/Logs'
    spec = {
        'Label': label(name),
        'ProgramArguments': [str(v) for v in command],
        'RunAtLoad': True,
        'KeepAlive': {'SuccessfulExit': False},  # restart on failure, like Restart=on-failure
        'ThrottleInterval': 10,
        'Umask': 0o077,
        'ProcessType': 'Background',
        'StandardOutPath': str(logs / (label(name) + '.log')),
        'StandardErrorPath': str(logs / (label(name) + '.log')),
    }
    if path:
        spec['EnvironmentVariables'] = {'PATH': path}
    return plistlib.dumps(spec)


def _domain():
    return f'gui/{os.getuid()}'


def _launchctl(*args, check=True):
    return _run(['launchctl', *args], check=check)


# --- common API ---

def install(name, description, command, limits=''):
    """Write the service definition, enable it at login and (re)start it now. Returns is_active()."""
    path = os.environ.get('PATH')  # the service finds `codex`/`node` like the installing shell does
    if is_macos():
        target = plist_path(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        (Path.home() / 'Library/Logs').mkdir(parents=True, exist_ok=True)
        target.write_bytes(launchd_plist(name, command, path))
        _launchctl('bootout', f'{_domain()}/{label(name)}', check=False)
        _launchctl('enable', f'{_domain()}/{label(name)}')
        _launchctl('bootstrap', _domain(), str(target))
    else:
        unit_dir = Path.home() / '.config/systemd/user'
        unit_dir.mkdir(parents=True, exist_ok=True)
        (unit_dir / name).write_text(systemd_unit(description, command, limits, path))
        _systemctl('daemon-reload')
        _systemctl('enable', name)
        _systemctl('restart', name)
    return is_active(name)


def is_active(name):
    if is_macos():
        result = _launchctl('print', f'{_domain()}/{label(name)}', check=False)
        return 'active' if result.returncode == 0 and 'state = running' in result.stdout else 'inactive'
    return _systemctl('is-active', name, check=False).stdout.strip() or 'inactive'


def start(name):
    if is_macos():
        if _launchctl('print', f'{_domain()}/{label(name)}', check=False).returncode:
            _launchctl('enable', f'{_domain()}/{label(name)}')
            _launchctl('bootstrap', _domain(), str(plist_path(name)))
        _launchctl('kickstart', f'{_domain()}/{label(name)}')
    else:
        _systemctl('start', name)


def restart(name):
    if is_macos():
        if _launchctl('print', f'{_domain()}/{label(name)}', check=False).returncode:
            start(name)
        else:
            _launchctl('kickstart', '-k', f'{_domain()}/{label(name)}')
    else:
        _systemctl('restart', name)
    return is_active(name)


def stop(name):
    """Stop now and do not start again at login (the definition file is kept)."""
    if is_macos():
        _launchctl('bootout', f'{_domain()}/{label(name)}', check=False)
        _launchctl('disable', f'{_domain()}/{label(name)}')
    else:
        _systemctl('disable', '--now', name)


def logs_hint(name):
    if is_macos():
        return f'tail -f ~/Library/Logs/{label(name)}.log'
    return f'journalctl --user -u {name} -f'
