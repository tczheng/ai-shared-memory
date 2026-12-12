"""Paths and OS integration that differ between macOS and Windows."""
import hashlib
import os
from pathlib import Path
import socket
import subprocess
import sys

VERSION = '1.9.1'
IS_WIN = os.name == 'nt'
IS_MAC = sys.platform == 'darwin'
HOME = Path.home()
BASE = Path(__file__).resolve().parent
APP_NAME = 'AI Memory Sync'
NO_WINDOW = 0x08000000 if IS_WIN else 0


def local_data_dir():
    if IS_MAC:
        return HOME / 'Library/Application Support' / APP_NAME
    if IS_WIN:
        return Path(os.environ.get('LOCALAPPDATA') or HOME / 'AppData/Local') / APP_NAME
    return HOME / '.local/share' / APP_NAME


def legacy_data_dir():
    """Windows 1.3 kept its data inside the portable folder."""
    path = BASE / 'data'
    return path if IS_WIN and (path / 'config.json').is_file() else None


def roaming():
    return Path(os.environ.get('APPDATA') or HOME / 'AppData/Roaming')


def devin_cache():
    if IS_WIN:
        return roaming() / 'Devin/User/acp-messages'
    return HOME / 'Library/Application Support/Devin/User/acp-messages'


def claude_sessions():
    if IS_WIN:
        return [HOME / 'AppData/Local/Packages/Claude_pzs8sxrjxfjjc/LocalCache/Roaming/Claude/local-agent-mode-sessions',
                roaming() / 'Claude/local-agent-mode-sessions']
    return [HOME / 'Library/Application Support/Claude/local-agent-mode-sessions']


def grok_cache():
    if IS_WIN:
        return roaming() / 'Grok Bot/sand-client-persistence'
    return HOME / 'Library/Application Support/Grok Bot/sand-client-persistence'


def orca_dirs():
    """Orca's own data folders (Electron userData); the first that exists is used."""
    if IS_WIN:
        return [roaming() / 'orca', roaming() / 'Orca']
    if IS_MAC:
        return [HOME / 'Library/Application Support/orca', HOME / 'Library/Application Support/Orca']
    return [HOME / '.config/orca', HOME / '.config/Orca']


def claude_code_homes():
    """Claude Code config folders: the default one, CLAUDE_CONFIG_DIR, and the accounts Orca keeps."""
    homes = [HOME / '.claude']
    if os.environ.get('CLAUDE_CONFIG_DIR'):
        homes.append(Path(os.environ['CLAUDE_CONFIG_DIR']))
    for base in orca_dirs():
        profiles = base / 'claude-profiles'
        if profiles.is_dir():
            for profile in sorted(profiles.iterdir()):
                if (profile / 'home').is_dir():
                    homes.append(profile / 'home')
    seen, result = set(), []
    for home in homes:
        try:
            key = os.path.normcase(os.path.realpath(home))
        except OSError:
            continue
        if key not in seen and home.is_dir():
            seen.add(key)
            result.append(home)
    return result


def gemini_cli_chats():
    return HOME / '.gemini/tmp'


def antigravity_sessions():
    """Cross-platform Google Antigravity conversation transcripts root (macOS, Windows, Linux)."""
    return HOME / '.gemini/antigravity/brain'


def drive_folders():
    names = ('My Drive', '我的云端硬盘', '我的雲端硬碟')
    candidates = []
    if IS_WIN:
        for letter in 'GHIJKLMNOPQRSTUVWXYZCDEF':
            for name in names:
                path = Path(letter + ':/') / name
                try:
                    if path.is_dir():
                        candidates.append(path)
                except OSError:
                    continue
        for extra in [HOME / 'Google Drive', *HOME.glob('*Google Drive*')]:
            if extra.is_dir():
                candidates.append(extra)
        return list(dict.fromkeys(candidates))
    roots = list((HOME / 'Library/CloudStorage').glob('GoogleDrive-*'))
    roots += list(Path('/Volumes').glob('GoogleDrive*'))
    roots += [HOME / 'Google Drive']
    docs = HOME / 'Documents'
    if docs.is_dir():
        roots += list(docs.glob('*Google Drive*')) + list(docs.glob('*/*Google Drive*'))
    for root in roots:
        for name in names:
            path = root / name
            if path.is_dir():
                candidates.append(path)
        if (root / 'AI-Shared-Memory').is_dir():
            candidates.append(root)
    return list(dict.fromkeys(candidates))


def machine_id(local):
    if IS_WIN:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Microsoft\Cryptography') as key:
                identity = winreg.QueryValueEx(key, 'MachineGuid')[0]
        except OSError:
            identity = socket.gethostname()
        return hashlib.sha256((identity + str(HOME)).encode()).hexdigest()[:16]
    import uuid
    local.mkdir(parents=True, exist_ok=True)
    path = local / 'device-id'
    try:
        with path.open('x', encoding='utf-8') as handle:
            handle.write(uuid.uuid4().hex)
    except FileExistsError:
        pass
    return path.read_text(encoding='utf-8').strip()


def try_lock(handle):
    """Take an exclusive OS lock that is released automatically after a crash."""
    try:
        if IS_WIN:
            import msvcrt
            handle.seek(0, 2)
            if handle.tell() == 0:
                handle.write(b'0')
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def unlock(handle):
    if IS_WIN:
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def open_path(path):
    if IS_WIN:
        os.startfile(str(path))
    elif IS_MAC:
        subprocess.Popen(['/usr/bin/open', str(path)])
    else:
        subprocess.Popen(['xdg-open', str(path)])


def reveal(path):
    """Show a file selected in Finder or Explorer so it can be dragged elsewhere."""
    if IS_WIN:
        subprocess.Popen(f'explorer /select,"{Path(path)}"')
    elif IS_MAC:
        subprocess.Popen(['/usr/bin/open', '-R', str(path)])
    else:
        open_path(Path(path).parent)


def ui_font():
    if IS_MAC:
        return 'PingFang SC', 12
    if IS_WIN:
        return 'Microsoft YaHei UI', 10
    return 'Noto Sans CJK SC', 10


def drive_running():
    """True or False when the Google Drive desktop client state is known, else None."""
    try:
        if IS_MAC:
            result = subprocess.run(['/usr/bin/pgrep', '-x', 'Google Drive'],
                                    capture_output=True, timeout=5)
            return result.returncode == 0 if result.returncode in (0, 1) else None
        if IS_WIN:
            result = subprocess.run(['tasklist', '/FI', 'IMAGENAME eq GoogleDriveFS.exe', '/NH'],
                                    capture_output=True, timeout=10, creationflags=NO_WINDOW)
            if result.returncode != 0:
                return None
            return b'googledrivefs.exe' in result.stdout.lower()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def bundle():
    """The .app that contains this code on macOS, else None."""
    for parent in BASE.parents:
        if parent.suffix == '.app':
            return parent
    return None


def translocated():
    return 'AppTranslocation' in str(BASE)


def bundle_version(app):
    import plistlib
    try:
        with (app / 'Contents/Info.plist').open('rb') as handle:
            return str(plistlib.load(handle).get('CFBundleShortVersionString') or '')
    except (OSError, ValueError):
        return ''


def other_copies():
    """Other installed copies whose version differs from the running one (macOS only)."""
    if not IS_MAC:
        return []
    current = bundle()
    name = APP_NAME + '.app'
    places = [Path('/Applications') / name, HOME / 'Applications' / name]
    found = []
    for path in places:
        try:
            if not path.is_dir() or (current and path.resolve() == current.resolve()):
                continue
        except OSError:
            continue
        version = bundle_version(path)
        if version and version != VERSION:
            found.append((str(path), version))
    return found


def search_command():
    """Command line a local agent can run to search the merged archive."""
    if translocated():
        return ''
    script = BASE / 'bridge.py'
    if IS_WIN:
        python = BASE / 'runtime/python.exe'
        if not python.is_file():
            python = Path(sys.executable).with_name('python.exe')
        return f'"{python}" "{script}" --search "关键词"'
    return f'"{sys.executable}" -I "{script}" --search "关键词"'
