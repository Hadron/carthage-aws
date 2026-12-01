"""SSM access to EC2 machines without guest SSH credentials."""

import asyncio
import base64
import contextlib
import dataclasses
import json
import logging
import os
from pathlib import Path
import re
import shlex
import signal
import socket
import tempfile
import uuid

from botocore.exceptions import ClientError
from carthage import sh
from .vm import AwsVm

__all__ = ['AwsSsmMixin', 'AwsSsmVm', 'SsmCommandResult']
logger = logging.getLogger(__name__)


async def _create_resource(create, release, **kwargs):
    """Retain ownership when a non-cancellable AWS thread finishes after cancellation."""
    task = asyncio.create_task(asyncio.to_thread(create, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        async def finish():
            try:
                resource = await task
                await asyncio.to_thread(release, resource)
            except Exception:
                logger.warning('Unable to release cancelled SSM resource', exc_info=True)
        cleanup = asyncio.create_task(finish())
        while not cleanup.done():
            # Repeated cancellation must not discard the eventual resource ID.
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(cleanup)
        raise


def _socat_quote(value):
    # socat understands double quotes/backslash escaping but not JSON's \\uXXXX.
    return json.dumps(value, ensure_ascii=False)


@dataclasses.dataclass(frozen=True)
class SsmCommandResult:
    """Completed Run Command result; output is UTF-8 as supplied by SSM.

    This is not an sh.RunningCommand. It exposes stdout, stderr, exit_code,
    bytes() and str() for callers consuming completed command results.
    """

    stdout: bytes
    stderr: bytes
    exit_code: int

    def __str__(self):
        return self.stdout.decode('utf-8', errors='replace')

    def __bytes__(self):
        return self.stdout


async def _stop_process(process):
    if process is None:
        return
    # Each helper has a private process group, including socat's forked children.
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(process.wait(), 5)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()


async def _local(*args):
    process = await asyncio.create_subprocess_exec(
        *map(str, args), stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True)
    try:
        out, err = await process.communicate()
        if process.returncode:
            # Never include argument vectors: session tokens and private filenames
            # can be present in helper commands.
            raise RuntimeError(f'{Path(args[0]).name} failed: {err.decode(errors="replace")}')
        return out
    finally:
        await _stop_process(process)


class AwsSsmMixin:
    """EC2 access through Systems Manager.

    The instance must have a running SSM agent, IAM permissions, endpoint
    connectivity, and socat/OpenSSL/SFTP installed. Select
    DebianLikeAwsSsmInstaller in the model's cloud-init plugins to provision
    Debian/Ubuntu guests, or supply a prepared AMI. This mixin never changes IAM.

    run_command supports _bg and _user only. Awaiting it waits for completion;
    output is captured text, not a binary or interactive command channel.
    Socket forwarding and filesystem access instead use binary-safe SSM port
    forwarding with mutually authenticated ephemeral TLS certificates.
    """

    rsync_uses_filesystem_access = True

    async def _ssm_client(self):
        await self.connection.async_become_ready()
        return self.connection.connection.client('ssm', region_name=self.connection.region)

    async def _ssm_script(self, script):
        if not self.id:
            raise RuntimeError('SSM access requires an existing EC2 instance')
        client = await self._ssm_client()
        response = await _create_resource(
            client.send_command,
            lambda r: client.cancel_command(CommandId=r['Command']['CommandId'], InstanceIds=[self.id]),
            InstanceIds=[self.id], DocumentName='AWS-RunShellScript',
            Parameters={'commands': [script], 'executionTimeout': ['3600']})
        command_id = response['Command']['CommandId']
        try:
            async with asyncio.timeout(3660):
                while True:
                    try:
                        result = await asyncio.to_thread(
                            client.get_command_invocation, CommandId=command_id, InstanceId=self.id)
                    except ClientError as exc:
                        if exc.response['Error']['Code'] != 'InvocationDoesNotExist':
                            raise
                        await asyncio.sleep(.5)
                        continue
                    if result['Status'] not in ('Pending', 'InProgress', 'Delayed', 'Cancelling'):
                        break
                    await asyncio.sleep(.5)
        except BaseException:
            # Best effort: a cancellation must not leave a command deliberately
            # running, but cleanup errors must not replace the original error.
            with contextlib.suppress(Exception):
                await asyncio.to_thread(client.cancel_command, CommandId=command_id, InstanceIds=[self.id])
            raise
        stdout = result.get('StandardOutputContent', '').encode()
        stderr = result.get('StandardErrorContent', '').encode()
        if len(stdout) >= 24000 or len(stderr) >= 8000 or b'output truncated' in (stdout + stderr).lower():
            raise RuntimeError('SSM Run Command output may be truncated; large output is unsupported')
        code = result['ResponseCode']
        if code != 0:
            if code < 0:
                raise RuntimeError(
                    f'SSM command ended with status {result["Status"]}: {stderr.decode(errors="replace")}')
            raise getattr(sh, f'ErrorReturnCode_{code}')(script, stdout, stderr)
        return SsmCommandResult(stdout, stderr, code)

    async def run_command(self, *args, _bg=True, _user=None, **kwargs):
        if kwargs:
            raise TypeError(f'Unsupported SSM run_command options: {", ".join(sorted(kwargs))}')
        if not isinstance(_bg, bool):
            raise TypeError('_bg must be a bool')
        if not args:
            raise TypeError('run_command requires a command')
        user = self.runas_user if _user is None else _user
        command = shlex.join([str(a) for a in args])
        if user != 'root':
            command = shlex.join(['runuser', '-u', user, '--', 'sh', '-c', command])
        return await self._ssm_script('cd / && exec ' + command)

    async def ssh_online(self):
        """Wait for the agent and the existing guest readiness command, not SSH."""
        error = None
        for _ in range(self.ssh_online_retries):
            try:
                async with asyncio.timeout(self.ssh_online_timeout):
                    await self.run_command('sh', '-c', self.ssh_online_command, _user='root')
                self._ssh_online_required = False
                return
            except (ClientError, sh.ErrorReturnCode, TimeoutError) as exc:
                error = exc
                await asyncio.sleep(1)
        raise TimeoutError(f'SSM readiness failed for {self.id}') from error

    @contextlib.asynccontextmanager
    async def _ssm_relay(self, destination, user):
        """Yield a verified TLS client address for a fixed guest destination."""
        unit = 'carthage-ssm-' + uuid.uuid4().hex
        remote_dir = '/run/' + unit
        plugin = self.config_layout.aws.ssm_session_manager_plugin
        config_dir = Path(self.config_layout.local_run_dir)
        config_dir.mkdir(parents=True, exist_ok=True)
        client = await self._ssm_client()
        session = None
        process = None
        async with self.machine_running(ssh_online=True):
            with tempfile.TemporaryDirectory(prefix='ssm-', dir=config_dir) as tmp:
                directory = Path(tmp)
                try:
                    await _local('openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                                 '-keyout', directory/'client.key', '-out', directory/'client.crt',
                                 '-days', '1', '-subj', '/CN=carthage-ssm-client')
                    (directory/'client.key').chmod(0o600)
                    public = base64.b64encode((directory/'client.crt').read_bytes()).decode()
                    relay = [
                        'socat', '-d', '-d', '-t', '60',
                        f'OPENSSL-LISTEN:0,bind=127.0.0.1,reuseaddr,fork,max-children=64,'
                        f'cert={remote_dir}/server.crt,key={remote_dir}/server.key,'
                        f'cafile={remote_dir}/client.crt,verify=1', destination]
                    # Guest keys are generated on the guest. Only public certificates
                    # pass through Run Command's parameters/output.
                    setup = f'''set -eu
umask 077
mkdir {remote_dir}
printf %s {public} | base64 -d > {remote_dir}/client.crt
openssl req -x509 -newkey rsa:2048 -nodes -keyout {remote_dir}/server.key \
    -out {remote_dir}/server.crt -days 1 -subj /CN=carthage-ssm-guest 2>/dev/null
chown -R {shlex.quote(user)} {remote_dir}
systemd-run --quiet --collect --unit={unit} --uid={shlex.quote(user)} --property=RuntimeMaxSec=3600 {shlex.join(relay)}
for attempt in $(seq 1 50); do
    port=$(journalctl -u {unit} -o cat --no-pager | \
        sed -n 's/.*listening on AF=2 127.0.0.1:\\([0-9]*\\).*/\\1/p' | head -n 1)
    if [ -n "$port" ]; then printf 'PORT=%s\\n' "$port"; cat {remote_dir}/server.crt; exit 0; fi
    sleep .1
done
journalctl -u {unit} -o cat --no-pager >&2
exit 1
'''
                    response = str(await self._ssm_script(setup))
                    match = re.search(r'^PORT=(\d+)$', response, re.M)
                    cert = response[response.index('-----BEGIN CERTIFICATE-----'):]
                    if match is None:
                        raise RuntimeError('Guest relay did not report a listening port')
                    (directory/'server.crt').write_text(cert)
                    with socket.socket() as reserve:
                        reserve.bind(('127.0.0.1', 0))
                        local_port = reserve.getsockname()[1]
                    session = await _create_resource(
                        client.start_session,
                        lambda r: client.terminate_session(SessionId=r['SessionId']),
                        Target=self.id,
                        DocumentName='AWS-StartPortForwardingSession',
                        Parameters={'portNumber': [match[1]], 'localPortNumber': [str(local_port)]})
                    session.pop('ResponseMetadata', None)
                    with (directory/'plugin.log').open('wb') as log:
                        process = await asyncio.create_subprocess_exec(
                            plugin, json.dumps(session), client.meta.region_name, 'StartSession', '',
                            json.dumps({'Target': self.id}), client.meta.endpoint_url,
                            stdin=asyncio.subprocess.DEVNULL, stdout=log, stderr=log,
                            start_new_session=True)
                    for _ in range(100):
                        if process.returncode is not None:
                            raise RuntimeError('Session Manager plugin exited before forwarding was ready')
                        try:
                            _reader, writer = await asyncio.open_connection('127.0.0.1', local_port)
                            writer.close()
                            await writer.wait_closed()
                            break
                        except OSError:
                            await asyncio.sleep(.1)
                    else:
                        raise TimeoutError('Session Manager plugin did not open its local port')
                    yield (f'OPENSSL:127.0.0.1:{local_port},'
                           f'cert={_socat_quote(str(directory/"client.crt"))},'
                           f'key={_socat_quote(str(directory/"client.key"))},'
                           f'cafile={_socat_quote(str(directory/"server.crt"))},'
                           'commonname=carthage-ssm-guest,verify=1')
                finally:
                    await _stop_process(process)
                    if session is not None:
                        with contextlib.suppress(Exception):
                            await asyncio.to_thread(client.terminate_session, SessionId=session['SessionId'])
                    # Run while the machine_running context is still held.
                    with contextlib.suppress(Exception):
                        await self._ssm_script(
                            f'systemctl stop {unit}; rm -rf -- {remote_dir}')

    @contextlib.asynccontextmanager
    async def socket_forward(self, path, user=None):
        """Expose a guest Unix stream socket through a private local listener.

        Concurrent clients receive independent guest connections. The guest sees
        the selected user's credentials, not those of the original local client.
        File descriptors/ancillary messages are not transported. After directional
        EOF, socat allows at most 60 seconds for the other direction to finish.
        Guest helper lifetime is bounded to one hour; broken streams fail rather
        than being transparently reconnected.
        """
        path = os.fspath(path)
        if not path.startswith('/') or any(c in path for c in '\n\r\x00'):
            raise ValueError('socket_forward requires an absolute Unix socket path')
        # socat quotes, independently of shell quotes, protect address separators.
        destination = 'UNIX-CONNECT:' + _socat_quote(path)
        user = self.runas_user if user is None else user
        async with self._ssm_relay(destination, user) as address:
            with tempfile.TemporaryDirectory(prefix='ssm-', dir=self.config_layout.local_run_dir) as tmp:
                local_socket = Path(tmp)/'socket'
                if len(os.fsencode(local_socket)) > 107:
                    raise ValueError('local_run_dir is too long for a Unix socket')
                process = await asyncio.create_subprocess_exec(
                    'socat', '-t', '60',
                    f'UNIX-LISTEN:{_socat_quote(str(local_socket))},fork,mode=0600', address,
                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
                try:
                    for _ in range(100):
                        if process.returncode is not None:
                            raise RuntimeError('Local socket relay exited')
                        if local_socket.exists():
                            break
                        await asyncio.sleep(.1)
                    else:
                        raise TimeoutError('Local socket relay did not start')
                    yield local_socket
                finally:
                    await _stop_process(process)

    @contextlib.asynccontextmanager
    async def filesystem_access(self, user=None):
        user = self.runas_user if user is None else user
        # Debian/Ubuntu as well as RPM installations are supported without an SSH
        # subsystem. The shell executes as the requested filesystem user.
        finder = ('for p in /usr/lib/openssh/sftp-server /usr/lib/sftp-server '
                  '/usr/libexec/openssh/sftp-server; do '
                  'if [ -x "$p" ]; then exec "$p"; fi; done; exit 127')
        destination = 'EXEC:' + _socat_quote('sh -c ' + shlex.quote(finder))
        async with self._ssm_relay(destination, user) as address:
            path = Path(tempfile.mkdtemp(prefix='ssm-fs-', dir=self.config_layout.local_run_dir))
            process = None
            try:
                with tempfile.TemporaryFile() as log:
                    process = await asyncio.create_subprocess_exec(
                        'socat', '-t', '60',
                        'EXEC:' + _socat_quote(shlex.join(['sshfs', '-f', '-o', 'passive', ':/', str(path)])), address,
                        stdin=asyncio.subprocess.DEVNULL, stdout=log, stderr=log,
                        start_new_session=True)
                    for _ in range(100):
                        if process.returncode is not None:
                            log.seek(0)
                            raise RuntimeError('SSM sshfs failed: ' + log.read().decode(errors='replace'))
                        if os.path.ismount(path):
                            break
                        await asyncio.sleep(.1)
                    else:
                        raise TimeoutError('SSM sshfs did not mount')
                    yield path
            finally:
                try:
                    if os.path.ismount(path):
                        await _local('fusermount3', '-uz', path)
                finally:
                    await _stop_process(process)
                    # Never recursively delete a mountpoint: if unmount failed,
                    # rmtree could delete files on the guest through the mount.
                    if not os.path.ismount(path):
                        path.rmdir()


class AwsSsmVm(AwsSsmMixin, AwsVm):
    """AwsVm using Systems Manager instead of SSH."""
