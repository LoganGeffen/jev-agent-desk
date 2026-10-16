"""Prepare or run an isolated offline Minecraft Desk client on Windows from WSL."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from urllib.request import urlopen
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[1]
AGENTCRAFT = Path('/home/logan/projects/jev-minecraft-agentcraft-20261015')
VANILLA = Path('/mnt/c/Users/logan/AppData/Roaming/.minecraft')
JAVA = Path('/mnt/c/Program Files (x86)/Minecraft Launcher/runtime/java-runtime-epsilon/windows-x64/java-runtime-epsilon/bin/java.exe')
VERSION = '26.3'
LOADER = '0.19.5'
FABRIC_API = '0.161.0+26.3'
MARKER = 'jev-minecraft-client-v1'


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')


def digest(path, algorithm):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, algorithm).hexdigest()


def verify(path, metadata):
    if not path.is_file():
        raise RuntimeError(f'Missing artifact: {path}')
    if 'size' in metadata and path.stat().st_size != metadata['size']:
        raise RuntimeError(f'Artifact size mismatch: {path}')
    for algorithm in ('sha256', 'sha1'):
        if algorithm in metadata and digest(path, algorithm) != metadata[algorithm]:
            raise RuntimeError(f'{algorithm} mismatch: {path}')
    return path


def download(url, path, metadata):
    if path.exists():
        return verify(path, metadata)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.download')
    try:
        with urlopen(url, timeout=30) as response, temporary.open('wb') as output:
            shutil.copyfileobj(response, output)
        verify(temporary, metadata)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def windows_path(path):
    return subprocess.check_output(['wslpath', '-w', str(path.resolve())], text=True).strip()


def allowed(rules, features=None):
    if not rules:
        return True
    features = features or {}
    result = False
    for rule in rules:
        os_rule = rule.get('os', {})
        if os_rule.get('name', 'windows') != 'windows':
            continue
        if os_rule.get('arch', 'x86_64') not in ('x86_64', 'amd64'):
            continue
        if 'version' in os_rule and not re.search(os_rule['version'], '10.0'):
            continue
        if any(features.get(key, False) != value for key, value in rule.get('features', {}).items()):
            continue
        result = rule['action'] == 'allow'
    return result


def arguments(entries, values):
    result = []
    for entry in entries:
        if isinstance(entry, dict):
            if not allowed(entry.get('rules'), {'has_custom_resolution': True}):
                continue
            entry = entry['value']
        for value in entry if isinstance(entry, list) else [entry]:
            result.append(re.sub(r'\$\{([^}]+)\}', lambda match: values[match[1]], value))
    return result


def argument_file(args):
    if any('\n' in value or '\r' in value or '\0' in value for value in args):
        raise ValueError('Java arguments must not contain control characters')
    return ''.join('"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"\n' for value in args)


def maven_path(name):
    group, artifact, version, *classifier = name.split(':')
    suffix = '-' + classifier[0] if classifier else ''
    return f'{group.replace(".", "/")}/{artifact}/{version}/{artifact}-{version}{suffix}.jar'


def fabric_artifact(library, destination):
    relative = maven_path(library['name'])
    url = library.get('url', 'https://maven.fabricmc.net/').rstrip('/') + '/' + relative
    metadata = {key: library[key] for key in ('sha256', 'sha1', 'size') if key in library}
    if not metadata.get('sha256') and not metadata.get('sha1'):
        with urlopen(url + '.sha256', timeout=30) as response:
            checksum = response.read().decode().strip().split()[0]
        if not re.fullmatch('[0-9a-f]{64}', checksum):
            raise RuntimeError(f'Invalid checksum from {url}.sha256')
        metadata['sha256'] = checksum
    return download(url, destination / relative, metadata), metadata


def instance_marker(instance):
    marker = instance / 'instance.json'
    if marker.exists():
        value = read_json(marker)
        if value.get('kind') != MARKER or value.get('instance') != str(instance):
            raise RuntimeError(f'Instance ownership mismatch: {instance}')
        return value
    if instance.exists() and any(instance.iterdir()):
        raise RuntimeError(f'Refusing to adopt a nonempty directory: {instance}')
    instance.mkdir(parents=True, exist_ok=True)
    value = {'kind': MARKER, 'instance': str(instance), 'instanceId': str(uuid.uuid4())}
    write_json(marker, value)
    return value


def prepare(options):
    instance = options.instance.resolve()
    owner = instance_marker(instance)
    if (instance / 'process.json').exists():
        status = control(instance, 'status')
        if status['state'] != 'stopped':
            raise RuntimeError('Stop the recorded client before preparing its files')
    vanilla = options.vanilla.resolve()
    metadata = read_json(vanilla / 'versions' / VERSION / f'{VERSION}.json')
    if metadata['id'] != VERSION or metadata['javaVersion']['majorVersion'] != 25:
        raise RuntimeError('Expected installed Minecraft 26.3 with Java 25')
    client_jar = verify(vanilla / 'versions' / VERSION / f'{VERSION}.jar', metadata['downloads']['client'])
    assets = vanilla / 'assets'
    index = verify(assets / 'indexes' / f'{metadata["assetIndex"]["id"]}.json', metadata['assetIndex'])
    objects = read_json(index)['objects']
    unique_assets = {value['hash']: value['size'] for value in objects.values()}
    print(f'Verifying {len(unique_assets)} installed asset objects (read-only)...', file=sys.stderr, flush=True)
    subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
                    windows_path(Path(__file__).with_suffix('.ps1')), '-Action', 'verify-assets',
                    '-Instance', windows_path(instance), '-Assets', windows_path(assets),
                    '-Index', windows_path(index)], check=True, stdout=subprocess.DEVNULL)

    print('Preparing Fabric and Windows libraries...', file=sys.stderr, flush=True)
    profile_path = instance / 'fabric-profile.json'
    if not profile_path.exists():
        url = f'https://meta.fabricmc.net/v2/versions/loader/{VERSION}/{LOADER}/profile/json'
        with urlopen(url, timeout=30) as response:
            write_json(profile_path, json.load(response))
    profile = read_json(profile_path)
    if profile['id'] != f'fabric-loader-{LOADER}-{VERSION}' or profile['inheritsFrom'] != VERSION:
        raise RuntimeError('Fabric profile does not match pinned versions')

    libraries, receipts = [], []
    for library in profile['libraries']:
        path, hashes = fabric_artifact(library, instance / 'libraries')
        libraries.append(path)
        receipts.append({'path': str(path), **hashes})
    fabric_names = {':'.join(library['name'].split(':')[:2]) for library in profile['libraries']}
    for library in metadata['libraries']:
        if not allowed(library.get('rules')) or 'natives-windows-arm64' in library['name']:
            continue
        if ':'.join(library['name'].split(':')[:2]) in fabric_names:
            continue
        artifact = library['downloads']['artifact']
        path = vanilla / 'libraries' / artifact['path']
        if path.exists():
            verify(path, artifact)
        else:
            path = download(artifact['url'], instance / 'libraries' / artifact['path'], artifact)
        libraries.append(path)
        receipts.append({'path': str(path), 'sha1': artifact['sha1']})
    libraries.append(client_jar)
    api, api_hash = fabric_artifact({'name': f'net.fabricmc.fabric-api:fabric-api:{FABRIC_API}'}, instance / 'libraries')
    mods = instance / 'mods'
    mods.mkdir(exist_ok=True)
    shutil.copyfile(api, mods / 'fabric-api.jar')
    mod = options.mod_jar.resolve()
    ready = mod.is_file()
    if ready:
        with zipfile.ZipFile(mod) as archive:
            mod_metadata = json.loads(archive.read('fabric.mod.json'))
        if mod_metadata['id'] != 'agentcraft':
            raise RuntimeError(f'Not an AgentCraft mod: {mod}')
        shutil.copyfile(mod, mods / 'agentcraft.jar')
        receipts.append({'path': str(mod), 'sha256': digest(mod, 'sha256')})
    elif options.start:
        raise RuntimeError(f'AgentCraft build is not ready: {mod}')

    native = instance / 'natives'
    for directory in ('java', 'jna', 'lwjgl', 'netty'):
        (native / directory).mkdir(parents=True, exist_ok=True)
    options_path = instance / 'options.txt'
    if not options_path.exists():
        options_path.write_text('version:5023\nrenderDistance:6\nsimulationDistance:5\nmaxFps:60\n'
                                'soundCategory_master:0.5\nsoundCategory_music:0.0\n'
                                'pauseOnLostFocus:false\nfullscreen:false\nguiScale:2\n'
                                'narrator:0\ntutorialStep:none\nonboardAccessibility:false\n'
                                'realmsNotifications:false\nautoJump:false\n', encoding='utf-8')
    player_id = uuid.UUID(bytes=hashlib.md5(('OfflinePlayer:' + options.player).encode()).digest(), version=3)
    values = {
        'auth_player_name': options.player, 'version_name': profile['id'],
        'game_directory': windows_path(instance), 'assets_root': windows_path(assets),
        'assets_index_name': metadata['assetIndex']['id'], 'auth_uuid': player_id.hex,
        'auth_access_token': '0', 'clientid': '', 'auth_xuid': '',
        'version_type': 'Jev Desk offline development', 'resolution_width': '1280', 'resolution_height': '720',
        'natives_directory': windows_path(native), 'launcher_name': 'jev-desk-dev', 'launcher_version': '1',
        'classpath': ';'.join(windows_path(path) for path in libraries),
    }
    jvm = [f'-Xmx{options.heap_mb}m', '-Xms256m', f'-Djev.minecraft.instance={owner["instanceId"]}']
    jvm += arguments(metadata['arguments']['jvm'], values)
    jvm += arguments(profile.get('arguments', {}).get('jvm', []), values)
    args = jvm + [profile['mainClass']] + arguments(metadata['arguments']['game'], values)
    args += arguments(profile.get('arguments', {}).get('game', []), values)
    argfile = instance / 'java.args'
    argfile.write_text(argument_file(args), encoding='utf-8')
    config = {
        'kind': MARKER, 'instanceId': owner['instanceId'], 'instance': windows_path(instance),
        'java': windows_path(options.java), 'argfile': windows_path(argfile), 'ready': ready,
        'bridgePort': options.bridge_port, 'devPort': options.dev_port, 'heapMb': options.heap_mb,
        'identity': 'offline development; no launcher account or authentication tokens used',
        'env': {'AGENTCRAFT_PORT': str(options.bridge_port), 'AGENTCRAFT_DEV_PORT': str(options.dev_port),
                'AGENTCRAFT_DEV': '1', 'AGENTCRAFT_AUTOWORLD': '1', 'AGENTCRAFT_FOREMAN': '1',
                'AGENTCRAFT_MUTE': '0', 'AGENTCRAFT_FOCUS': '0',
                'AGENTCRAFT_DEV_TEST': '1' if options.dev_test else '0'},
        'verification': {'assets': len(unique_assets), 'assetIndexSha1': metadata['assetIndex']['sha1'],
                         'clientSha1': metadata['downloads']['client']['sha1'], 'libraries': receipts,
                         'fabricApi': api_hash},
    }
    write_json(instance / 'launch.json', config)
    return {'state': 'prepared' if ready else 'waiting_for_mod', 'instance': str(instance),
            'config': str(instance / 'launch.json'), 'modJar': str(mod), 'assetsVerified': len(unique_assets),
            'classpathEntries': len(libraries), 'offline': True, 'gameLaunched': False}


def control(instance, action):
    result = subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
                             windows_path(Path(__file__).with_suffix('.ps1')), '-Action', action,
                             '-Instance', windows_path(instance)], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip())
    return json.loads(result.stdout)


def stop(instance):
    from websockets.sync.client import connect

    authorization = control(instance, 'stop')
    if authorization['state'] == 'stopped':
        return authorization
    port = authorization['owner']['devPort']
    with connect(f'ws://127.0.0.1:{port}', open_timeout=5, proxy=None) as socket:
        hello = json.loads(socket.recv(timeout=5))
        if hello.get('type') != 'dev.hello':
            raise RuntimeError('Recorded port did not identify itself as the DevBridge')
        socket.send(json.dumps({'id': 'launcher-stop', 'type': 'dev.quit'}))
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        state = control(instance, 'status')
        if state['state'] == 'stopped':
            return state
        time.sleep(1)
    raise RuntimeError('Quit requested, but the recorded game has not exited; no process was killed')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--prepare-only', action='store_true')
    action.add_argument('--start', action='store_true')
    action.add_argument('--status', action='store_true')
    action.add_argument('--stop', action='store_true')
    parser.add_argument('--instance', type=Path, default=ROOT / '.run/minecraft-client')
    parser.add_argument('--vanilla', type=Path, default=VANILLA)
    parser.add_argument('--java', type=Path, default=JAVA)
    parser.add_argument('--mod-jar', type=Path, default=AGENTCRAFT / 'mod/build/libs/agentcraft-0.1.0.jar')
    parser.add_argument('--bridge-port', type=int, default=28778)
    parser.add_argument('--dev-port', type=int, default=28779)
    parser.add_argument('--heap-mb', type=int, default=1536)
    parser.add_argument('--player', default='LoganDesk')
    parser.add_argument('--dev-test', action='store_true', help='Enable task-only DevBridge test commands')
    options = parser.parse_args()
    if not (512 <= options.heap_mb <= 1536):
        parser.error('--heap-mb must be between 512 and 1536')
    if not all(1024 <= port <= 65535 for port in (options.bridge_port, options.dev_port)) or options.bridge_port == options.dev_port:
        parser.error('ports must be distinct, between 1024 and 65535')
    if not re.fullmatch('[A-Za-z0-9_]{1,16}', options.player):
        parser.error('--player must be 1–16 letters, digits or underscores')
    try:
        if options.status or options.stop:
            instance = options.instance.resolve()
            result = stop(instance) if options.stop else control(instance, 'status')
        else:
            if not options.java.is_file():
                raise RuntimeError(f'Missing Windows Java 25: {options.java}')
            result = prepare(options)
            if options.start:
                result = control(options.instance.resolve(), 'start')
        print(json.dumps(result, indent=2))
    except (OSError, RuntimeError, ValueError, KeyError, zipfile.BadZipFile, subprocess.CalledProcessError) as error:
        print(f'Minecraft client: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
