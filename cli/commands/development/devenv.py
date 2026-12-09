# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
Development environment commands.

This module provides CLI commands for managing Docker-based development environments.

Migrated from cli/devenv/commands.py.
"""
import os
import re
import itertools
import subprocess
from pathlib import Path
import click

from ...core.group_usage import LagerGroup
from ...gateway_auth import container_store_mount
from ...core.param_types import EnvVarType
from ...sort_utils import natural_sort_key
from ...config import (
    read_lager_json,
    write_lager_json,
    get_devenv_json,
    find_devenv_config_path,
    make_config_path,
    LAGER_CONFIG_FILE_NAME,
    get_global_config_file_path,
    devenv_config_list,
    expand_devenv_path,
)


@click.group(cls=LagerGroup)
def devenv():
    """
    Manage development environments
    """
    pass


existing_dir_type = click.Path(
    exists=True,
    file_okay=False,
    dir_okay=True,
    readable=True,
    resolve_path=True,
)


def _validate_docker_image_name(image):
    """
    Validate Docker image name format.

    Valid formats:
    - name (e.g., 'ubuntu')
    - name:tag (e.g., 'ubuntu:20.04')
    - registry/name (e.g., 'lagerdata/devenv-cortexm')
    - registry/name:tag (e.g., 'lagerdata/devenv-cortexm:latest')
    """
    import re
    # Docker image name pattern: optional registry, name, optional tag
    # Simplified pattern that covers common cases
    pattern = r'^[a-zA-Z0-9]([a-zA-Z0-9._/-]*[a-zA-Z0-9])?(:[a-zA-Z0-9._-]+)?$'
    if not re.match(pattern, image):
        return False
    # Additional checks
    if image.startswith('/') or image.endswith('/'):
        return False
    if '//' in image:
        return False
    return True


def _print_terminal_info(config_path, args):
    """Print the resolved docker command and a readable breakdown of it."""
    def collect(*flags):
        out = []
        for i, tok in enumerate(args[:-1]):
            if tok in flags:
                out.append(args[i + 1])
        return out

    click.secho('Resolved docker command:', fg='green')
    click.echo(f'  {" ".join(args)}')
    click.echo()
    click.echo(f'Config:   {config_path}')
    click.echo(f'Image:    {args[-1] if args else ""}')

    mounts = collect('-v')
    if mounts:
        click.echo('Mounts:')
        for item in mounts:
            click.echo(f'  {item}')

    envs = collect('-e', '--env') + [t.split('=', 1)[1] for t in args if t.startswith('--env=')]
    if envs:
        click.echo('Environment:')
        for item in envs:
            click.echo(f'  {item}')

    ports = collect('-p')
    if ports:
        click.echo('Ports:')
        for item in ports:
            click.echo(f'  {item}')

    networks = [t.split('=', 1)[1] for t in args if t.startswith('--network=')]
    if networks:
        click.echo(f'Network:  {networks[0]}')
    platforms = collect('--platform')
    if platforms:
        click.echo(f'Platform: {platforms[0]}')

    click.echo()
    click.secho('(--info: nothing was launched)', fg='yellow')


@devenv.command()
@click.pass_context
@click.option('--image', prompt='Docker image', default='lagerdata/devenv-cortexm', show_default=True, help='Docker image name')
@click.option('--mount-dir', prompt='Source code mount directory in docker container',
              default='/app', show_default=True, help='Mount directory path')
@click.option('--shell', help='Shell executable path', default=None)
def create(ctx, image, mount_dir, shell):
    """
    Create development environment
    """
    # Validate Docker image name format
    if not _validate_docker_image_name(image):
        click.secho(f"Error: Invalid Docker image name: '{image}'", fg='red', err=True)
        click.echo("Valid formats:", err=True)
        click.echo("  - name (e.g., 'ubuntu')", err=True)
        click.echo("  - name:tag (e.g., 'ubuntu:20.04')", err=True)
        click.echo("  - registry/name (e.g., 'lagerdata/devenv-cortexm')", err=True)
        click.echo("  - registry/name:tag (e.g., 'lagerdata/devenv-cortexm:latest')", err=True)
        ctx.exit(1)

    if shell is None:
        if image.startswith('lagerdata/'):
            shell = '/bin/bash'
        else:
            shell = click.prompt('Path to shell executable in docker image', default='/bin/bash')

    config_path = find_devenv_config_path()

    if config_path and os.path.exists(config_path):
        data = read_lager_json(config_path)
        if 'DEVENV' in data:
            answer = click.confirm(f'DEVENV section already exists in {config_path}; overwrite?')
            if not answer:
                ctx.exit(0)
    else:
        if config_path is None:
            config_path = make_config_path(os.getcwd())
        data = {}
        # Create the file if it doesn't exist
        Path(config_path).touch()

    data['DEVENV'] = {
        'image': image,
        'mount_dir': mount_dir,
        'shell': shell
    }

    # Handle permission errors gracefully
    try:
        write_lager_json(data, config_path)
    except PermissionError:
        click.secho(f'Error: Permission denied writing to {config_path}', fg='red', err=True)
        click.echo('Make sure the directory is writable.', err=True)
        ctx.exit(1)
    except Exception as e:
        click.secho(f'Error writing to {config_path}: {e}', fg='red', err=True)
        ctx.exit(1)

    click.echo(f'Created devenv config in {config_path}')


@devenv.command()
@click.pass_context
@click.option('--mount', '-m', help='Name of volume to mount', required=False)
@click.option('--user', '-u', help='User to run as', required=False, default=None)
@click.option('--group', '-g', help='Group to run as', required=False, default=None)
@click.option('--name', '-n', help='Set Container name', required=False)
@click.option('--detach/--no-detach', '-d', help='Run container as detached', required=False, default=False, is_flag=True)
@click.option('--port', '-p', help='Do port forwarding', required=False, multiple=True)
@click.option('--entrypoint', help='Container entrypoint', required=False)
@click.option('--network', help='Network mode', required=False)
@click.option('--platform', help='Platform', required=False)
@click.option('--attach', '-a', 'attach_container', help='Attach to a running container by name', required=False, default=None)
@click.option('--shell', '-s', help='Shell to use when attaching (default: config shell or /bin/bash)', required=False, default=None)
@click.option('--volume', '-v', 'volumes', help='Bind-mount a host path into the container (HOST:CONTAINER[:ro]). Repeatable.', required=False, multiple=True)
@click.option('--env', '-e', help='Set an environment variable in the container (FOO=BAR). Repeatable.', required=False, multiple=True, type=EnvVarType())
@click.option('--passenv', help='Pass an environment variable through from the current environment. Repeatable.', required=False, multiple=True)
@click.option('--info', is_flag=True, default=False, help='Show the resolved docker command and config, then exit without launching.')
def terminal(ctx, mount, user, group, name, detach, port, entrypoint, network, platform, attach_container, shell, volumes, env, passenv, info):
    """
    Start interactive terminal
    """
    path, data = get_devenv_json()
    if 'DEVENV' not in data:
        click.secho(f'No devenv configuration found in {path}', fg='red', err=True)
        click.echo(f'Please run `lager devenv create` first to set up your development environment.', err=True)
        ctx.exit(1)
    devenv_config = data['DEVENV']

    if attach_container:
        # `or`, not a .get default: an explicit empty config shell would reach
        # `docker exec` as an empty command.
        shell_cmd = shell or devenv_config.get('shell') or '/bin/bash'
        attach_args = ['docker', 'exec', '-it', attach_container, shell_cmd]
        try:
            proc = subprocess.run(attach_args, check=False)
        except FileNotFoundError:
            click.secho("Error: Docker is not installed or not in PATH", fg='red', err=True)
            ctx.exit(1)
        ctx.exit(proc.returncode)

    image = devenv_config.get('image')
    source_dir = os.path.dirname(path)
    mount_dir = devenv_config.get('mount_dir')
    working_dir = mount_dir
    args = [
        'docker',
        'run',
        '-it',
        '--init',
    ]
    ssh_sock = os.getenv('SSH_AUTH_SOCK')
    if ssh_sock:
        args.extend(['-v', f'{ssh_sock}:{ssh_sock}', '-e', f'SSH_AUTH_SOCK={ssh_sock}'])

    keypath = Path(os.getenv('HOME', ''), '.ssh/id_ed25519')
    if keypath.is_file():
        args.extend(['-v', f'{keypath}:/root/.ssh/id_ed25519:ro'])

    known_hosts = Path(os.getenv('HOME', ''), '.ssh/known_hosts')
    if known_hosts.is_file():
        args.extend(['-v', f'{known_hosts}:/root/.ssh/known_hosts:ro'])

    repo_root_relative_path = devenv_config.get('repo_root_relative_path')

    # Precedence: CLI flag wins, else fall back to the .lager value.
    if user is None:
        user = devenv_config.get('user')
    if group is None:
        group = devenv_config.get('group')
    macaddr = devenv_config.get('macaddr')
    hostname = devenv_config.get('hostname')

    entrypoint = entrypoint or devenv_config.get('entrypoint')
    if entrypoint:
        args.extend(['--entrypoint', entrypoint])

    # docker run has no `--group` flag; user and group are combined into `--user user:group`
    # (matching `lager exec`). A group with no user yields `--user :group`.
    user_group = ''
    if user:
        user_group += user
    if group:
        user_group += f':{group}'
    if user_group:
        args.extend(['--user', user_group])
    if macaddr:
        args.extend(['--mac-address', macaddr])
    if hostname:
        args.extend(['--hostname', hostname])

    if mount:
        args.extend(['--mount', f'source={mount},target={mount_dir}'])
    else:
        if repo_root_relative_path:
            root = Path(os.path.join(source_dir, repo_root_relative_path)).resolve()
            if source_dir.startswith(str(root)):
                trailing = source_dir[len(str(root)):]
                if trailing.startswith('/'):
                    trailing = trailing[1:]
                working_dir = os.path.join(mount_dir, trailing)
            source_dir = root

        args.extend(['-v', f'{source_dir}:{mount_dir}'])

    if name:
        args.extend(['--name', name])

    # network / platform: CLI flag wins, else fall back to the .lager value.
    network = network or devenv_config.get('network')
    if network:
        args.append(f'--network={network}')

    # ports: config-defined first, then any -p passed on the command line.
    all_ports = [*devenv_config_list(devenv_config.get('ports')), *port]
    args.extend(itertools.chain(*zip(itertools.repeat('-p'), all_ports)))

    platform = platform or devenv_config.get('platform')
    if platform:
        args.extend(['--platform', platform])

    if detach:
        args.extend(['-d'])
    else:
        args.extend(['--rm'])

    global_config_path = get_global_config_file_path()
    if os.path.exists(global_config_path):
        args.extend([
            '--env=LAGER_CONFIG_FILE_DIR=/lager',
            '-v',
            f'{global_config_path}:/lager/{LAGER_CONFIG_FILE_NAME}'
        ])

    # The gateway login, so nested `lager` calls reach gated boxes. Ahead of the
    # config and command-line mounts and env, so a project can override it.
    auth_mount = container_store_mount(
        (*devenv_config_list(devenv_config.get('volumes')), *volumes))
    if auth_mount:
        volume, assignment = auth_mount
        args.extend(['-v', volume, '--env', assignment])

    # Custom bind mounts: config-defined first, then any passed on the command line.
    # Specs may use ~, environment variables, and ${PROJECT_ROOT} for portability.
    project_root = os.path.dirname(path)
    for vol in (*devenv_config_list(devenv_config.get('volumes')), *volumes):
        args.extend(['-v', expand_devenv_path(vol, project_root)])

    # Environment variables: config-defined, then --env, then --passenv passthrough.
    for var in (*devenv_config_list(devenv_config.get('environment')), *env):
        args.extend(['--env', var])
    for var_name in passenv:
        if var_name in os.environ:
            args.extend(['--env', f'{var_name}={os.environ[var_name]}'])

    args.extend(['-w', working_dir])

    args.append(image)

    if info:
        _print_terminal_info(path, args)
        ctx.exit(0)

    try:
        proc = subprocess.run(args, check=False)
    except FileNotFoundError:
        click.secho("Error: Docker is not installed or not in PATH", fg='red', err=True)
        click.echo("Please install Docker from: https://docs.docker.com/get-docker/", err=True)
        ctx.exit(1)
    except PermissionError:
        click.secho("Error: Permission denied running Docker", fg='red', err=True)
        click.echo("Possible solutions:", err=True)
        click.echo("  - Add your user to the docker group: sudo usermod -aG docker $USER", err=True)
        click.echo("  - Then log out and back in, or run: newgrp docker", err=True)
        click.echo("  - Or run with sudo (not recommended)", err=True)
        ctx.exit(1)
    except Exception as e:
        click.secho(f"Error running Docker: {e}", fg='red', err=True)
        ctx.exit(1)

    ctx.exit(proc.returncode)


@devenv.command(name='add')
@click.argument('command_name')
@click.argument('command', required=False)
@click.option('--warn/--no-warn', default=True, help='Whether to print a warning if overwriting an existing command.', show_default=True)
def add(command_name, command, warn):
    """
    Add command to devenv
    """
    # Validate command name (only alphanumeric, dashes, and underscores)
    if not re.match(r'^[a-zA-Z0-9_-]+$', command_name):
        click.secho('Error: Command name can only contain letters, numbers, dashes, and underscores', fg='red', err=True)
        click.get_current_context().exit(1)

    path, data = get_devenv_json()
    if 'DEVENV' not in data:
        click.secho(f'No devenv configuration found in {path}', fg='red', err=True)
        click.echo(f'Please run `lager devenv create` first to set up your development environment.', err=True)
        click.get_current_context().exit(1)

    if not command:
        while True:
            command = click.prompt('Please enter the command', default='', show_default=False)
            if command and command.strip():
                break
            click.secho('Error: Command cannot be empty', fg='red', err=True)

    # Validate command is not empty (for when passed as argument)
    if not command or command.strip() == "":
        click.secho('Error: Command cannot be empty', fg='red', err=True)
        click.get_current_context().exit(1)

    key = f'cmd.{command_name}'
    if key in data['DEVENV'] and warn:
        click.echo(f'Command `{command_name}` already exists, overwriting.', err=True)
        click.echo(f'Previous value: {data["DEVENV"][key]}', err=True)

    data['DEVENV'][key] = command

    # Handle permission errors gracefully
    try:
        write_lager_json(data, path)
    except PermissionError:
        click.secho(f'Error: Permission denied writing to {path}', fg='red', err=True)
        click.echo('Make sure the file is writable.', err=True)
        click.get_current_context().exit(1)
    except Exception as e:
        click.secho(f'Error writing to {path}: {e}', fg='red', err=True)
        click.get_current_context().exit(1)

    click.echo(f'Added command: {command_name}')


@devenv.command(name='delete')
@click.argument('command_name')
# `delete` always edits the current project's devenv. Kept, hidden from --help,
# so scripts that pass --devenv still run.
@click.option('--devenv', '_devenv', hidden=True, metavar='foo',
              help="Has no effect: delete edits the current project's devenv")
def delete(command_name, _devenv):
    """
    Delete command from devenv
    """
    path, data = get_devenv_json()
    if 'DEVENV' not in data:
        click.secho(f'No devenv configuration found in {path}', fg='red', err=True)
        click.echo(f'Please run `lager devenv create` first to set up your development environment.', err=True)
        click.get_current_context().exit(1)

    key = f'cmd.{command_name}'
    if key not in data['DEVENV']:
        click.secho(f'Command `{command_name}` does not exist', fg='red', err=True)
        click.get_current_context().exit(1)

    del data['DEVENV'][key]

    # Handle permission errors gracefully
    try:
        write_lager_json(data, path)
    except PermissionError:
        click.secho(f'Error: Permission denied writing to {path}', fg='red', err=True)
        click.echo('Make sure the file is writable.', err=True)
        click.get_current_context().exit(1)
    except Exception as e:
        click.secho(f'Error writing to {path}: {e}', fg='red', err=True)
        click.get_current_context().exit(1)

    click.echo(f'Deleted command: {command_name}')


@devenv.command()
def commands():
    """
    List devenv commands
    """
    path, data = get_devenv_json()
    if 'DEVENV' not in data:
        click.secho(f'No devenv configuration found in {path}', fg='red', err=True)
        click.echo(f'Please run `lager devenv create` first to set up your development environment.', err=True)
        click.get_current_context().exit(1)

    devenv_config = data['DEVENV']
    cmds = {k.split('.', 1)[1]: v for k, v in devenv_config.items() if k.startswith('cmd.')}

    if not cmds:
        click.echo('No commands defined')
        return

    for name, command in sorted(cmds.items(), key=lambda x: natural_sort_key(x[0])):
        click.secho(name, fg='green', nl=False)
        click.echo(f': {command}')


def _load_devenv_section():
    """Return (path, data, section) for the project DEVENV config, or exit."""
    path, data = get_devenv_json()
    if 'DEVENV' not in data:
        click.secho(f'No devenv configuration found in {path}', fg='red', err=True)
        click.echo('Please run `lager devenv create` first to set up your development environment.', err=True)
        click.get_current_context().exit(1)
    return path, data, data['DEVENV']


def _save_devenv(path, data):
    """Write devenv config back to disk with consistent error handling."""
    try:
        write_lager_json(data, path)
    except PermissionError:
        click.secho(f'Error: Permission denied writing to {path}', fg='red', err=True)
        click.echo('Make sure the file is writable.', err=True)
        click.get_current_context().exit(1)
    except Exception as e:
        click.secho(f'Error writing to {path}: {e}', fg='red', err=True)
        click.get_current_context().exit(1)


@devenv.group(name='mount')
def mount_group():
    """
    Manage persistent bind-mounts / volumes for the devenv container
    """
    pass


@mount_group.command(name='add')
@click.argument('spec')
def mount_add(spec):
    """
    Add a volume SPEC to the DEVENV `volumes` list.

    SPEC is in Docker `-v` form: HOST:CONTAINER[:ro] for a host bind-mount,
    or NAME:CONTAINER for a named volume.
    """
    spec = spec.strip()
    if ':' not in spec:
        click.secho(
            f'Error: invalid volume "{spec}". Expected HOST:CONTAINER[:ro] '
            '(e.g. /host/path:/container/path or myvol:/data).',
            fg='red', err=True)
        click.get_current_context().exit(1)

    path, data, section = _load_devenv_section()
    volumes = devenv_config_list(section.get('volumes'))
    if spec in volumes:
        click.echo(f'Volume already configured: {spec}')
        return
    volumes.append(spec)
    section['volumes'] = volumes
    _save_devenv(path, data)
    click.echo(f'Added volume: {spec}')


@mount_group.command(name='remove')
@click.argument('spec')
def mount_remove(spec):
    """
    Remove a volume SPEC from the DEVENV `volumes` list.
    """
    spec = spec.strip()
    path, data, section = _load_devenv_section()
    volumes = devenv_config_list(section.get('volumes'))
    if spec not in volumes:
        click.secho(f'Volume not found: {spec}', fg='red', err=True)
        click.get_current_context().exit(1)
    volumes = [v for v in volumes if v != spec]
    if volumes:
        section['volumes'] = volumes
    else:
        section.pop('volumes', None)
    _save_devenv(path, data)
    click.echo(f'Removed volume: {spec}')


@mount_group.command(name='list')
def mount_list():
    """
    List configured volumes.
    """
    _, _, section = _load_devenv_section()
    volumes = devenv_config_list(section.get('volumes'))
    if not volumes:
        click.echo('No volumes configured')
        return
    for vol in volumes:
        click.echo(vol)


@devenv.group(name='env')
def env_group():
    """
    Manage persistent environment variables for the devenv container
    """
    pass


@env_group.command(name='set')
@click.argument('assignment', type=EnvVarType())
def env_set(assignment):
    """
    Set an environment variable ASSIGNMENT (FOO=BAR) in the DEVENV
    `environment` list. Replaces any existing value for the same variable.
    """
    name = assignment.split('=', 1)[0]
    path, data, section = _load_devenv_section()
    environment = devenv_config_list(section.get('environment'))

    new_env = []
    replaced = False
    for entry in environment:
        if entry.split('=', 1)[0] == name:
            if not replaced:
                new_env.append(assignment)
                replaced = True
            # drop any duplicate entries for the same variable
        else:
            new_env.append(entry)
    if not replaced:
        new_env.append(assignment)

    section['environment'] = new_env
    _save_devenv(path, data)
    click.echo(f'Set environment variable: {assignment}')


@env_group.command(name='unset')
@click.argument('name')
def env_unset(name):
    """
    Remove environment variable NAME from the DEVENV `environment` list.
    """
    path, data, section = _load_devenv_section()
    environment = devenv_config_list(section.get('environment'))
    remaining = [e for e in environment if e.split('=', 1)[0] != name]
    if len(remaining) == len(environment):
        click.secho(f'Environment variable not found: {name}', fg='red', err=True)
        click.get_current_context().exit(1)
    if remaining:
        section['environment'] = remaining
    else:
        section.pop('environment', None)
    _save_devenv(path, data)
    click.echo(f'Unset environment variable: {name}')


@env_group.command(name='list')
def env_list():
    """
    List configured environment variables.
    """
    _, _, section = _load_devenv_section()
    environment = devenv_config_list(section.get('environment'))
    if not environment:
        click.echo('No environment variables configured')
        return
    for entry in environment:
        click.echo(entry)


# Scalar DEVENV keys settable via `lager devenv set` (replace semantics).
SETTABLE_SCALAR_KEYS = (
    'image', 'mount_dir', 'shell', 'user', 'group', 'entrypoint',
    'hostname', 'macaddr', 'network', 'platform', 'repo_root_relative_path',
)
# List keys with no dedicated editor; `set` appends to these.
SETTABLE_APPEND_KEYS = ('ports',)
# Convenience singular aliases accepted on the command line.
DEVENV_KEY_ALIASES = {'port': 'ports'}
# List keys that have richer dedicated editors.
LIST_KEYS_WITH_EDITORS = {
    'volumes': 'lager devenv mount',
    'environment': 'lager devenv env',
}


@devenv.command(name='set')
@click.argument('key')
@click.argument('value')
def set_(key, value):
    """
    Set a DEVENV configuration KEY to VALUE.

    Scalar keys (image, mount_dir, shell, user, group, hostname, macaddr,
    network, platform, repo_root_relative_path) are replaced. The `ports`
    list key is appended to. Use `lager devenv mount` / `lager devenv env`
    for volumes / environment.
    """
    ctx = click.get_current_context()
    key = DEVENV_KEY_ALIASES.get(key, key)
    if key in LIST_KEYS_WITH_EDITORS:
        click.secho(
            f'Error: edit `{key}` with `{LIST_KEYS_WITH_EDITORS[key]}`.',
            fg='red', err=True)
        ctx.exit(1)
    if key not in SETTABLE_SCALAR_KEYS and key not in SETTABLE_APPEND_KEYS:
        valid = ', '.join(SETTABLE_SCALAR_KEYS + SETTABLE_APPEND_KEYS)
        click.secho(f'Error: unknown devenv key "{key}". Valid keys: {valid}.', fg='red', err=True)
        ctx.exit(1)
    if key == 'image' and not _validate_docker_image_name(value):
        click.secho(f"Error: Invalid Docker image name: '{value}'", fg='red', err=True)
        ctx.exit(1)

    path, data, section = _load_devenv_section()
    if key in SETTABLE_APPEND_KEYS:
        values = devenv_config_list(section.get(key))
        if value in values:
            click.echo(f'{key} already contains: {value}')
            return
        values.append(value)
        section[key] = values
        _save_devenv(path, data)
        click.echo(f'Added {key}: {value}')
    else:
        section[key] = value
        _save_devenv(path, data)
        click.echo(f'Set {key} = {value}')


@devenv.command(name='unset')
@click.argument('key')
def unset(key):
    """
    Remove a DEVENV configuration KEY entirely (scalar or list).
    """
    key = DEVENV_KEY_ALIASES.get(key, key)
    path, data, section = _load_devenv_section()
    if key not in section:
        click.secho(f'devenv key not set: {key}', fg='red', err=True)
        click.get_current_context().exit(1)
    del section[key]
    _save_devenv(path, data)
    click.echo(f'Unset {key}')


@devenv.command(name='show')
def show():
    """
    Print the resolved DEVENV configuration.
    """
    path, _, section = _load_devenv_section()
    scalars = {k: v for k, v in section.items()
               if not k.startswith('cmd.') and not isinstance(v, (list, tuple))}
    lists = {k: v for k, v in section.items() if isinstance(v, (list, tuple))}
    cmds = {k.split('.', 1)[1]: v for k, v in section.items() if k.startswith('cmd.')}

    click.secho(f'DEVENV ({path})', fg='green')
    for key in sorted(scalars):
        click.echo(f'  {key}: {scalars[key]}')
    for key in sorted(lists):
        click.echo(f'  {key}:')
        for item in devenv_config_list(lists[key]):
            click.echo(f'    - {item}')
    if cmds:
        click.echo('  commands:')
        for name in sorted(cmds, key=natural_sort_key):
            click.echo(f'    {name}: {cmds[name]}')
