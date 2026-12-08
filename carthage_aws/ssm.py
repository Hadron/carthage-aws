# Copyright (C) 2026, Hadron Industries, Inc.
# Carthage is free software; you can redistribute it and/or modify
# it under the terms of the GNU Lesser General Public License version 3
# as published by the Free Software Foundation. It is distributed
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the file
# LICENSE for details.
"""SSM access to EC2 machines without guest SSH credentials."""

import asyncio
import base64
import contextlib
from collections.abc import Callable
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
from carthage.ssh import sftp_server_locations
from carthage.machine import MachineCommandArgs, MachineCommandStream, filesystem_from_stream
from .vm import AwsVm

__all__ = []
logger = logging.getLogger(__name__)
_pending_cleanup = set()


def _background_cleanup(awaitable):
    """Retain cleanup until completion and report ordinary failures."""
    async def finish():
        try:
            await awaitable
        except Exception:
            logger.warning('Unable to clean up SSM resource', exc_info=True)
    task = asyncio.create_task(finish())
    _pending_cleanup.add(task)
    task.add_done_callback(_pending_cleanup.discard)
    return task


async def _cleanup(awaitable):
    """Wait for owned cleanup, but let cancellation detach the caller promptly.

    Cleanup continues in a retained, shielded task if the caller is cancelled.
    Loop shutdown or process termination can still prevent remote cleanup.
    """
    task = _background_cleanup(awaitable)
    caller = asyncio.current_task()
    if caller is not None and caller.cancelling():
        return
    await asyncio.shield(task)


async def _create_resource(create, release, **kwargs):
    """Run synchronous acquisition without losing a late response on cancellation.

    On success, return the response and transfer release responsibility to the
    caller.  If cancelled before that transfer, propagate cancellation promptly
    and retain a background task that waits for creation and calls release with
    the complete response.  Both callables run in threads; cancellation cannot
    stop an in-flight SDK request.  Cleanup failures are logged, not substituted
    for the original cancellation.  Cleanup requires a running event loop and is
    best effort, not a guarantee across process shutdown.
    """
    task = asyncio.create_task(asyncio.to_thread(create, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        async def finish():
            resource = await task
            await asyncio.to_thread(release, resource)
        _background_cleanup(finish())
        raise


@contextlib.asynccontextmanager
async def _ssm_session(client, **kwargs):
    """Own a port-forwarding session, including late creation and exit cleanup."""
    def release(response):
        return client.terminate_session(SessionId=response['SessionId'])
    session = await _create_resource(client.start_session, release, **kwargs)
    try:
        yield session
    finally:
        await _cleanup(asyncio.to_thread(release, session))


def _socat_quote(value):
    # JSON's \\uXXXX escapes are not understood by socat.  Reject control
    # characters and surrogate code points rather than address a different file.
    if any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value):
        raise ValueError('Unsupported control character or surrogate in socat address')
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


__all__ += ['SsmCommandResult']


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


async def _close_command_stream(local, process):
    """Initiate stdin EOF before bounded, best-effort relay termination."""
    with contextlib.suppress(OSError):
        local.shutdown(socket.SHUT_WR)
    try:
        # Give socat time to forward EOF before terminating its process group.
        # A stalled network must not hold context teardown indefinitely.
        await asyncio.wait_for(process.wait(), 1)
    except TimeoutError:
        pass
    finally:
        await _stop_process(process)


async def _start_session_plugin(plugin, session, client, target, log):
    """Pass session credentials through the plugin's supported child environment."""
    return await asyncio.create_subprocess_exec(
        plugin, 'AWS_SSM_START_SESSION_RESPONSE', client.meta.region_name, 'StartSession', '',
        json.dumps({'Target': target}), client.meta.endpoint_url,
        stdin=asyncio.subprocess.DEVNULL, stdout=log, stderr=log,
        start_new_session=True,
        env={**os.environ, 'AWS_SSM_START_SESSION_RESPONSE': json.dumps(session)})


async def _local(*args):
    """Execute local argv without a shell and return captured stdout bytes.

    Log argv at debug level; failures include argv, status and decoded stderr.
    Arguments and stderr are not redacted.  On exit, stop the private process
    group, retaining cleanup in the background if the caller is cancelled.
    """
    args = tuple(map(str, args))
    logger.debug('Running local SSM helper: %r', args)
    process = await asyncio.create_subprocess_exec(
        *map(str, args), stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True)
    try:
        out, err = await process.communicate()
        if process.returncode:
            raise RuntimeError(f'{args!r} failed ({process.returncode}): {err.decode(errors="replace")}')
        return out
    finally:
        await _cleanup(_stop_process(process))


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
            _background_cleanup(asyncio.to_thread(
                client.cancel_command, CommandId=command_id, InstanceIds=[self.id]))
            raise
        stdout = result.get('StandardOutputContent', '').encode()
        stderr = result.get('StandardErrorContent', '').encode()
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
        stack = contextlib.AsyncExitStack()
        try:
            await stack.enter_async_context(self.machine_running(ssh_online=True))
            directory = Path(stack.enter_context(
                tempfile.TemporaryDirectory(prefix='ssm-', dir=config_dir)))
            stack.push_async_callback(
                self._ssm_script, f'systemctl stop {unit}; rm -rf -- {remote_dir}')
            await _local('openssl', 'req', '-x509', '-newkey', 'ec',
                         '-pkeyopt', 'ec_paramgen_curve:secp384r1', '-nodes',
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
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:secp384r1 -nodes -keyout {remote_dir}/server.key \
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
            session = await stack.enter_async_context(_ssm_session(
                client, Target=self.id,
                DocumentName='AWS-StartPortForwardingSession',
                Parameters={'portNumber': [match[1]], 'localPortNumber': [str(local_port)]}))
            session.pop('ResponseMetadata', None)
            with (directory/'plugin.log').open('wb') as log:
                process = await _start_session_plugin(plugin, session, client, self.id, log)
            stack.push_async_callback(_stop_process, process)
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
            # The stack owns the guest lifetime and certificate directory until
            # teardown finishes, even if a caller stops waiting for cleanup.
            await _cleanup(stack.aclose())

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
        if not isinstance(path, str) or not path.startswith('/') or any(c in path for c in '\n\r\x00'):
            raise ValueError('socket_forward requires an absolute Unix socket path')
        if len(os.fsencode(path)) > 107:
            raise ValueError('Unix socket path is too long')
        # socat quotes, independently of shell quotes, protect address separators.
        destination = 'UNIX-CONNECT:' + _socat_quote(path)
        user = self.runas_user if user is None else user
        async with self._ssm_relay(destination, user) as address:
            with tempfile.TemporaryDirectory(prefix='ssm-', dir=self.config_layout.local_run_dir) as tmp:
                local_socket = Path(tmp)/'socket'
                if len(os.fsencode(local_socket)) > 107:
                    raise ValueError('local_run_dir is too long for a Unix socket')
                listener = f'UNIX-LISTEN:{_socat_quote(str(local_socket))},fork,mode=0600,unlink-early'
                local_socket.unlink(missing_ok=True)
                process = await asyncio.create_subprocess_exec(
                    'socat', '-t', '60', listener, address,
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
                    await _cleanup(_stop_process(process))

    @contextlib.asynccontextmanager
    async def socket_service(self, command: Callable[[Path], MachineCommandArgs], *,
                             user=None, stderr: Callable[[bytes], None] | None = None):  # pylint: disable=unused-argument
        """Run a foreground Unix service and expose independent local connections.

        SSM cannot stream guest stderr callbacks: service diagnostics remain in
        the guest journal under the carthage-ssm-service-* unit. The callback is
        accepted for Machine API compatibility but is not invoked. Remote service
        exit status is not available through this context.

        Context exit attempts to stop the owned systemd service and remove its
        socket directory, even when the body fails. Teardown is best effort,
        not a guarantee of remote termination after connectivity loss. The guest
        unit has a one-hour lifetime; callers should configure protocol-appropriate
        idle timeouts because network disconnect detection may be delayed.
        """
        user = self.runas_user if user is None else user
        unit = 'carthage-ssm-service-' + uuid.uuid4().hex
        directory = Path('/run') / unit
        path = directory / 'socket'
        args = command(path)
        if isinstance(args, (str, bytes)) or not args:
            raise ValueError('socket_service requires an argv sequence')
        args = tuple(args)
        stack = contextlib.AsyncExitStack()
        try:
            await stack.enter_async_context(self.machine_running(ssh_online=True))
            stack.push_async_callback(
                self._ssm_script, f'systemctl stop {unit}; rm -rf -- {directory}')
            await self._ssm_script(
                f'set -eu; mkdir -m 700 {directory}; chown {shlex.quote(user)} {directory}; '
                f'systemd-run --quiet --collect --unit={unit} --uid={shlex.quote(user)} '
                f'--expand-environment=no --property=RuntimeMaxSec=3600 {shlex.join(list(map(os.fspath, args)))}; '
                f'for attempt in $(seq 1 100); do test ! -S {path} || exit 0; sleep .1; done; '
                f'journalctl -u {unit} -o cat --no-pager >&2; exit 1')
            local = await stack.enter_async_context(self.socket_forward(path, user=user))
            yield local
        finally:
            await _cleanup(stack.aclose())

    @contextlib.asynccontextmanager
    async def command_stream(self, command: MachineCommandArgs, *, user=None,
                             stderr: Callable[[bytes], None] | None = None):  # pylint: disable=unused-argument
        """Borrow a full-duplex binary descriptor for one remote command.

        Descriptors are borrowed, valid only in this context, and closed by the
        transport; callers must not close them. Context exit closes command stdin
        by initiating EOF before stopping the relay. It does not guarantee that
        an arbitrary command exits: commands may ignore stdin, and a network
        failure can delay delivery of EOF. No remote exit status is available,
        and EOF alone does not distinguish success from command/transport failure.

        Guest command stderr stays in the relay's guest journal, not protocol
        stdout; the optional diagnostic callback is accepted but never invoked.
        After directional EOF the relay permits up to 60 seconds for the other
        direction. Guest helpers have a one-hour lifetime. Callers should apply
        protocol-appropriate idle timeouts rather than rely on prompt disconnect
        detection or remote process termination.
        """
        if not command or isinstance(command, (str, bytes)):
            raise ValueError('command_stream requires an argv sequence')
        user = self.runas_user if user is None else user
        script = 'exec ' + shlex.join(list(map(os.fspath, command)))
        # Encode the shell program so socat's EXEC parser cannot reinterpret argv.
        encoded = base64.b64encode(script.encode()).decode()
        shell = 'exec sh -c "$(printf %s ' + encoded + ' | base64 -d)"'
        destination = 'EXEC:' + _socat_quote('sh -c ' + shlex.quote(shell))
        stack = contextlib.AsyncExitStack()
        try:
            address = await stack.enter_async_context(self._ssm_relay(destination, user))
            local, child = socket.socketpair()
            stack.callback(local.close)
            stack.callback(child.close)
            # This private bridge exposes only borrowed descriptors; subprocess
            # objects and their I/O machinery do not escape the context.
            process = await asyncio.create_subprocess_exec(
                'socat', '-t', '60', 'STDIO', address,
                stdin=child.fileno(), stdout=child.fileno(), stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True)
            child.close()
            stack.push_async_callback(_close_command_stream, local, process)
            yield MachineCommandStream(read_fd=local.fileno(), write_fd=local.fileno())
        finally:
            await _cleanup(stack.aclose())

    @contextlib.asynccontextmanager
    async def filesystem_access(self, user=None):
        # Debian/Ubuntu and RPM installations need no SSH subsystem.
        finder = (f'for p in {shlex.join(sftp_server_locations)}; do '
                  'if [ -x "$p" ]; then exec "$p"; fi; done; exit 127')
        async with self.command_stream(['sh', '-c', finder], user=user) as stream:
            async with filesystem_from_stream(stream) as path:
                yield path


__all__ += ['AwsSsmMixin']


class AwsSsmVm(AwsSsmMixin, AwsVm):
    """AwsVm using Systems Manager instead of SSH."""


__all__ += ['AwsSsmVm']
