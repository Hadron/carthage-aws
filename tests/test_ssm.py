# Copyright (C) 2026, Hadron Industries, Inc.
# Carthage is free software; you can redistribute it and/or modify
# it under the terms of the GNU Lesser General Public License version 3
# as published by the Free Software Foundation. It is distributed
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the file
# LICENSE for details.
"""SSM protocol/provisioning tests and integration with the normal AWS test layout."""
# pytest fixtures intentionally share their names with test arguments.
# Keep SSM coverage together in this test module.
# pylint: disable=redefined-outer-name,too-many-lines
import asyncio
import json
import os
from pathlib import Path
import socket
import shutil
import subprocess
import threading
import tempfile
import uuid

import boto3
from botocore.stub import Stubber
import pytest
import yaml
from carthage import base_injector, AsyncInjector, InjectionKey, dependency_quote, sh
from carthage.config import ConfigLayout
from carthage.machine import Machine
from carthage.modeling import CarthageLayout, MachineModel, NetworkConfigModel, machine_implementation_key
from carthage.cloud_init import CloudInitConfig, CloudInitPlugin
import carthage_aws
from carthage_aws import AwsSsmVm
from carthage_aws.ssm import (
    AwsSsmMixin, SsmCommandResult, _create_resource, _socat_quote,
    _pending_cleanup, _cleanup, _ssm_session, _local, _start_session_plugin,
)
from carthage_aws.ssm_cloud_init import DebianLikeAwsSsmInstaller, _INSTALLER

@pytest.fixture
def ci_iam_script():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        'provision_ci_iam', Path(__file__).with_name('provision_ci_iam.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ci_iam_policy_scope(ci_iam_script):
    policy = ci_iam_script.runner_policy('arn:aws:iam::123456789012:role/guest',
                                        'arn:aws:iam::123456789012:instance-profile/guest')
    statements = policy['Statement']
    assert statements[0]['Action'] == ['ec2:*', 'ssm:*']
    assert statements[1] == {
        'Effect': 'Allow', 'Action': 'iam:PassRole',
        'Resource': 'arn:aws:iam::123456789012:role/guest',
        'Condition': {'StringEquals': {'iam:PassedToService': 'ec2.amazonaws.com'}}}
    assert [s['Action'] for s in statements[2:]] == ['iam:GetInstanceProfile', 'iam:GetRole']
    assert all(s['Resource'] != '*' for s in statements[1:])


@pytest.mark.parametrize('apply,account,groups,remove_groups,message', [
    (True, 'wrong', [], False, 'confirm-account'),
    (True, '123456789012', [{'name': 'shared'}], False, 'Inherited permissions'),
    (False, None, [{'name': 'shared'}], False, None),
])
def test_ci_iam_apply_guards(ci_iam_script, monkeypatch, tmp_path,  # pylint: disable=too-many-arguments,too-many-positional-arguments
                             apply, account, groups, remove_groups, message):
    from unittest.mock import Mock
    iam = Mock()
    before = {'user': {'Arn': 'arn:aws:iam::123456789012:user/runner'},
              'attached': [], 'inline': {}, 'groups': groups}
    monkeypatch.setattr(ci_iam_script, 'snapshot', lambda *_: before)
    monkeypatch.setattr(ci_iam_script, 'optional', lambda *_args, **_kwargs: None)
    backup = tmp_path/'permissions.json'
    kwargs = {'apply': apply, 'confirm_account': account,
              'snapshot_path': backup, 'remove_groups': remove_groups}
    if message:
        with pytest.raises(ValueError, match=message):
            ci_iam_script.provision(iam, 'runner', 'guest', 'aws', '123456789012', **kwargs)
    else:
        plan = ci_iam_script.provision(iam, 'runner', 'guest', 'aws', '123456789012', **kwargs)
        assert plan['remove_groups'] == ['shared']
    assert not iam.mock_calls
    assert not backup.exists()


def test_ci_iam_existing_role_refuses_shared_permissions(ci_iam_script, monkeypatch):
    from unittest.mock import Mock
    iam = Mock()
    role_arn = 'arn:aws:iam::123456789012:role/guest'
    monkeypatch.setattr(ci_iam_script, 'snapshot', lambda *_: {
        'user': {'Arn': 'arn:aws:iam::123456789012:user/runner'},
        'attached': [], 'inline': {}, 'groups': []})
    monkeypatch.setattr(ci_iam_script, 'optional',
                        lambda _iam, operation, _key, **_kwargs:
                        {'Arn': role_arn} if operation == 'get_role' else None)
    monkeypatch.setattr(ci_iam_script, 'items',
                        lambda _iam, operation, _key, **_kwargs:
                        [{'PolicyArn': 'arn:aws:iam::aws:policy/AdministratorAccess'}]
                        if operation == 'list_attached_role_policies' else [])
    with pytest.raises(ValueError, match='refusing shared-role mutation'):
        ci_iam_script.provision(iam, 'runner', 'guest', 'aws', '123456789012')
    assert not iam.mock_calls


def test_ssm_iam_read_only():
    import ast
    tree = ast.parse(Path(__file__).read_text(encoding='utf-8'))
    exercise_ast = next(node for node in tree.body
                        if isinstance(node, ast.AsyncFunctionDef) and node.name == 'exercise')
    calls = [node.func.attr for node in ast.walk(exercise_ast)
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
             and isinstance(node.func.value, ast.Name) and node.func.value.id == 'iam']
    assert calls == ['get_instance_profile']


@pytest.mark.parametrize('resource', ['command', 'session'])
def test_cancel_during_resource_creation(resource):
    async def check():
        client = boto3.client('ssm', region_name='us-east-1',
                              aws_access_key_id='testing', aws_secret_access_key='testing')
        entered, release_thread = threading.Event(), threading.Event()
        def block(**_kwargs):
            entered.set()
            assert release_thread.wait(5)
        with Stubber(client) as stub:
            if resource == 'command':
                cid = '00000000-0000-0000-0000-000000000000'
                stub.add_response('send_command', {'Command': {'CommandId': cid}})
                stub.add_response('cancel_command', {}, {'CommandId': cid})
                create = client.send_command
                def release(resource):
                    return client.cancel_command(CommandId=resource['Command']['CommandId'])
                params = {'DocumentName': 'AWS-RunShellScript'}
                operation = 'SendCommand'
            else:
                sid = 'session-test'
                stub.add_response('start_session', {
                    'SessionId': sid, 'StreamUrl': 'wss://example.test', 'TokenValue': 'test'})
                stub.add_response('terminate_session', {'SessionId': sid}, {'SessionId': sid})
                create = client.start_session
                def release(resource):
                    return client.terminate_session(SessionId=resource['SessionId'])
                params = {'Target': 'i-00000000000000000'}
                operation = 'StartSession'
            client.meta.events.register('before-parameter-build.ssm.' + operation, block)
            task = asyncio.create_task(_create_resource(create, release, **params))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 1)
                assert not release_thread.is_set()
                assert _pending_cleanup
            finally:
                release_thread.set()
            await asyncio.wait_for(asyncio.gather(*_pending_cleanup), 5)
            stub.assert_no_pending_responses()
    asyncio.run(check())


def test_cancel_polling_does_not_wait_for_cancel_command():
    async def check():
        client = boto3.client('ssm', region_name='us-east-1',
                              aws_access_key_id='testing', aws_secret_access_key='testing')
        polling, finish_poll, cancelling, finish_cancel = (threading.Event() for _ in range(4))
        def poll_gate(**_kwargs):
            polling.set()
            assert finish_poll.wait(5)
        def cancel_gate(**_kwargs):
            cancelling.set()
            assert finish_cancel.wait(5)
        client.meta.events.register('after-call.ssm.GetCommandInvocation', poll_gate)
        client.meta.events.register('before-parameter-build.ssm.CancelCommand', cancel_gate)
        with Stubber(client) as stub:
            cid = '00000000-0000-0000-0000-000000000000'
            stub.add_response('send_command', {'Command': {'CommandId': cid}})
            stub.add_response('get_command_invocation', {'Status': 'Success', 'ResponseCode': 0})
            stub.add_response('cancel_command', {}, {'CommandId': cid, 'InstanceIds': [CommandMachine.id]})
            machine = CommandMachine(client)
            task = asyncio.create_task(machine.run_command('true'))
            try:
                assert await asyncio.to_thread(polling.wait, 5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 1)
                assert await asyncio.to_thread(cancelling.wait, 5)
                assert not finish_cancel.is_set()
                finish_cancel.set()
                await asyncio.wait_for(asyncio.gather(*_pending_cleanup), 5)
            finally:
                finish_cancel.set()
                finish_poll.set()
            # Join the in-flight SDK worker before leaving its Stubber scope.
            for _ in range(100):
                try:
                    stub.assert_no_pending_responses()
                    break
                except AssertionError:
                    await asyncio.sleep(.01)
            stub.assert_no_pending_responses()
    asyncio.run(check())


@pytest.mark.parametrize('cancel_body', [False, True])
def test_cleanup_remains_owned_after_cancellation(cancel_body):
    async def check():
        entered, finish, released = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def release():
            entered.set()
            await finish.wait()
            released.set()
        async def operation():
            if cancel_body:
                try:
                    await asyncio.Future()
                finally:
                    await _cleanup(release())
            else:
                await _cleanup(release())
        task = asyncio.create_task(operation())
        await asyncio.sleep(0)
        if not cancel_body:
            await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert not released.is_set()
        finish.set()
        await asyncio.wait_for(asyncio.gather(*_pending_cleanup), 5)
        assert released.is_set()
    asyncio.run(check())


@pytest.mark.parametrize('failed', [False, True])
def test_session_context_terminates(failed):
    async def check():
        client = boto3.client('ssm', region_name='us-east-1',
                              aws_access_key_id='testing', aws_secret_access_key='testing')
        response = {'SessionId': 'test-session', 'StreamUrl': 'wss://example.test', 'TokenValue': 'testing'}
        with Stubber(client) as stub:
            stub.add_response('start_session', response, {'Target': 'i-test'})
            stub.add_response('terminate_session', {}, {'SessionId': 'test-session'})
            try:
                async with _ssm_session(client, Target='i-test') as session:
                    assert session == response
                    if failed:
                        raise ValueError('body failed')
            except ValueError:
                assert failed
            stub.assert_no_pending_responses()
    asyncio.run(check())


def test_local_diagnostics_include_argv(caplog):
    import sys
    caplog.set_level('DEBUG', logger='carthage_aws.ssm')
    with pytest.raises(RuntimeError) as error:
        asyncio.run(_local(sys.executable, '-c', 'import sys; sys.stderr.write("failure"); sys.exit(3)',
                           'argument with spaces'))
    assert 'argument with spaces' in str(error.value)
    assert 'failure' in str(error.value)
    assert 'argument with spaces' in caplog.text


def test_plugin_session_uses_child_environment(tmp_path):
    import sys
    from types import SimpleNamespace
    plugin = tmp_path/'plugin'
    plugin.write_text(f'#!{sys.executable}\nimport os,sys,json\n'
                      'assert "TokenValue" not in " ".join(sys.argv)\n'
                      'print(json.loads(os.environ[sys.argv[1]])["TokenValue"])\n')
    plugin.chmod(0o700)
    client = SimpleNamespace(meta=SimpleNamespace(region_name='us-east-1', endpoint_url='https://example.test'))
    async def check():
        with tempfile.TemporaryFile() as log:
            process = await _start_session_plugin(str(plugin), {'TokenValue': 'test-token'}, client, 'i-test', log)
            assert await asyncio.wait_for(process.wait(), 5) == 0
            log.seek(0)
            assert log.read() == b'test-token\n'
        assert 'AWS_SSM_START_SESSION_RESPONSE' not in os.environ
    asyncio.run(check())


@pytest.mark.skipif(shutil.which('socat') is None, reason='requires controller socat')
@pytest.mark.parametrize('filename', [
    'café.sock', 'a : , " \\.sock', 'a,mode=0777.sock', 'a!!EXEC:id.sock',
    'a;$(false).sock', 'literal\\n.sock',
])
def test_socat_socket_path_quoting(filename):
    # Exercise socat's parser, rather than assuming JSON is equivalent quoting.
    with tempfile.TemporaryDirectory(prefix='sock-') as tmp:
        path = Path(tmp)/filename
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(path))
            listener.listen()
            listener.settimeout(5)
            process = subprocess.Popen(  # pylint: disable=consider-using-with
['socat', '-t', '2', 'STDIO', 'UNIX-CONNECT:' + _socat_quote(str(path))],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                with listener.accept()[0] as connection:
                    connection.sendall(b'quoted-path-ok')
                out, err = process.communicate(timeout=5)
                assert process.returncode == 0, err
                assert out == b'quoted-path-ok'
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()


@pytest.mark.parametrize('character', [chr(i) for i in range(32)] + ['\ud800', '\udfff'])
def test_socat_rejects_unrepresentable_characters(character):
    with pytest.raises(ValueError):
        _socat_quote('/tmp/a' + character + '.sock')


@pytest.mark.skipif(any(shutil.which(tool) is None for tool in ('openssl', 'socat')),
                    reason='requires OpenSSL and socat')
def test_ec_certificates_with_mutual_tls(socket_directory):
    import time
    directory = socket_directory
    for peer in ('client', 'server'):
        asyncio.run(_local('openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt',
                           'ec_paramgen_curve:secp384r1', '-nodes',
                           '-keyout', directory/f'{peer}.key', '-out', directory/f'{peer}.crt',
                           '-days', '1', '-subj', f'/CN=carthage-ssm-{peer}'))
    with socket.socket() as reserve:
        reserve.bind(('127.0.0.1', 0))
        port = reserve.getsockname()[1]
    server_address = (f'OPENSSL-LISTEN:{port},bind=127.0.0.1,reuseaddr,fork,verify=1,'
                      f'cert={directory}/server.crt,key={directory}/server.key,cafile={directory}/client.crt')
    client_address = (f'OPENSSL:127.0.0.1:{port},verify=1,commonname=carthage-ssm-server,'
                      f'cert={directory}/client.crt,key={directory}/client.key,cafile={directory}/server.crt')
    with subprocess.Popen(['socat', server_address, 'EXEC:cat'], stderr=subprocess.PIPE) as server:
        try:
            for _ in range(50):
                try:
                    with socket.create_connection(('127.0.0.1', port), timeout=.1):
                        break
                except OSError:
                    time.sleep(.02)
            else:
                pytest.fail('TLS listener did not start')
            client = subprocess.run(['socat', '-T', '3', 'STDIO', client_address],
                                    input=b'ec-mutual-tls', capture_output=True, timeout=5, check=False)
            assert client.returncode == 0, client.stderr
            assert client.stdout == b'ec-mutual-tls'
        finally:
            server.terminate()
            server.wait(timeout=5)


@pytest.fixture
def socket_directory():
    # pytest's descriptive tmp_path names can exceed sockaddr_un.sun_path.
    with tempfile.TemporaryDirectory(prefix='sock-') as directory:
        yield Path(directory)


@pytest.mark.skipif(shutil.which('socat') is None, reason='requires controller socat')
@pytest.mark.parametrize('entry', ['file', 'socket', 'symlink', 'dangling'])
def test_socket_listener_unlinks_without_following(socket_directory, monkeypatch, entry):
    import contextlib
    from types import SimpleNamespace

    # Keep paths short and exercise relative local_run_dir and ancestor symlinks.
    monkeypatch.chdir(socket_directory)
    Path('real').mkdir()
    Path('local').symlink_to('real', target_is_directory=True)
    canary = Path('canary').absolute()
    canary.write_text('unchanged', encoding='utf-8')
    temporary_directory = tempfile.TemporaryDirectory

    def directory_with_entry(*args, **kwargs):
        # The caller owns and enters the returned context manager.
        directory = temporary_directory(*args, **kwargs)  # pylint: disable=consider-using-with
        path = Path(directory.name)/'socket'
        if entry == 'file':
            path.write_text('stale', encoding='utf-8')
        elif entry == 'socket':
            with socket.socket(socket.AF_UNIX) as stale:
                stale.bind(str(path))
        else:
            path.symlink_to(canary if entry == 'symlink' else canary.with_name('missing'))
        return directory

    monkeypatch.setattr(tempfile, 'TemporaryDirectory', directory_with_entry)

    class RelayMachine(AwsSsmMixin):
        runas_user = 'root'

        def __init__(self):
            self.config_layout = SimpleNamespace(local_run_dir='local')

        @contextlib.asynccontextmanager
        async def _ssm_relay(self, destination, user):
            assert user == self.runas_user
            assert destination == 'UNIX-CONNECT:' + _socat_quote(str(target))
            yield destination

    async def check():
        async def echo(reader, writer):
            writer.write(await reader.read(100))
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        async with await asyncio.start_unix_server(echo, path=str(target)):
            async with RelayMachine().socket_forward(target) as local:
                assert local.is_socket() and not local.is_symlink()
                assert local.stat().st_mode & 0o777 == 0o600
                reader, writer = await asyncio.open_unix_connection(str(local))
                writer.write(b'exact-path')
                await writer.drain()
                assert await asyncio.wait_for(reader.readexactly(10), 5) == b'exact-path'
                writer.close()
                await writer.wait_closed()
            assert not local.exists()
        assert canary.read_text(encoding='utf-8') == 'unchanged'

    target = Path('target.sock').absolute()
    asyncio.run(check())


@pytest.mark.skipif(shutil.which('socat') is None, reason='requires controller socat')
def test_command_stream_binary_and_exact_arguments():
    import contextlib
    import sys

    class RelayMachine(AwsSsmMixin):
        runas_user = 'nobody'

        @contextlib.asynccontextmanager
        async def _ssm_relay(self, destination, user):
            assert user == 'nobody'
            yield destination

    async def check():
        value = 'spaces " \\ ;,$(false)\n café'
        command = [sys.executable, '-c',
                   'import os,sys; os.write(1,sys.argv[1].encode()); '
                   'os.write(2,b"diagnostic"); '
                   'data=os.read(0,4096); os.write(1,data)', value]
        diagnostics = []
        async with RelayMachine().command_stream(command, stderr=diagnostics.append) as stream:
            fd = stream.read_fd
            def exchange():
                payload = bytes(range(256)) * 4
                os.write(stream.write_fd, payload)
                expected = value.encode() + payload
                output = b''
                while len(output) < len(expected):
                    chunk = os.read(stream.read_fd, 4096)
                    if not chunk:
                        break
                    output += chunk
                assert output == expected
            await asyncio.wait_for(asyncio.to_thread(exchange), 10)
        with pytest.raises(OSError):
            os.fstat(fd)
        assert not diagnostics
    asyncio.run(check())


@pytest.mark.skipif(shutil.which('socat') is None, reason='requires controller socat')
@pytest.mark.parametrize('fail_body', [False, True])
def test_command_stream_exit_delivers_stdin_eof(tmp_path, fail_body):
    import contextlib
    import sys

    marker = tmp_path / 'stdin-eof'

    class RelayMachine(AwsSsmMixin):
        runas_user = 'root'

        @contextlib.asynccontextmanager
        async def _ssm_relay(self, destination, user):
            assert user == 'root'
            try:
                yield destination  # Real socat; only AWS/TLS setup is replaced.
            finally:
                assert marker.read_bytes() == b'payload'

    async def check():
        command = [sys.executable, '-c',
                   'import os,pathlib,sys; os.write(1,b"ready"); '
                   'data=sys.stdin.buffer.read(); '
                   'pathlib.Path(sys.argv[1]).write_bytes(data)', str(marker)]
        try:
            async with RelayMachine().command_stream(command) as stream:
                fd = stream.write_fd
                assert await asyncio.wait_for(
                    asyncio.to_thread(os.read, stream.read_fd, 5), 5) == b'ready'
                os.write(fd, b'payload')
                assert not marker.exists()
                if fail_body:
                    raise ValueError('body')
        except ValueError:
            assert fail_body
        assert marker.read_bytes() == b'payload'
        with pytest.raises(OSError):
            os.fstat(fd)

    asyncio.run(check())


@pytest.mark.parametrize('fail_body', [False, True])
def test_socket_service_identity_and_owned_cleanup(fail_body):
    import contextlib
    events = []

    class ServiceMachine(AwsSsmMixin):
        runas_user = 'nobody'

        @contextlib.asynccontextmanager
        async def machine_running(self, **kwargs):
            assert kwargs == {'ssh_online': True}
            events.append('running')
            try:
                yield
            finally:
                events.append('stopped')

        async def _ssm_script(self, script):
            if script.startswith('set -eu;'):
                assert '--uid=nobody' in script
                assert '--expand-environment=no' in script
                assert str(guest[0]) in script
                events.append('start-service')
            else:
                assert script.startswith('systemctl stop carthage-ssm-service-')
                events.append('stop-service')

        @contextlib.asynccontextmanager
        async def socket_forward(self, path, user=None):
            assert path == guest[0] and user == 'nobody'
            events.append('forward')
            try:
                yield Path('/controller/socket')
            finally:
                events.append('unforward')

    guest = []
    def command(path):
        assert isinstance(path, Path) and path.is_absolute()
        guest.append(path)
        return ['service', path]

    async def check():
        try:
            async with ServiceMachine().socket_service(command) as local:
                assert local == Path('/controller/socket')
                if fail_body:
                    raise ValueError('body')
        except ValueError:
            assert fail_body
        assert events == ['running', 'start-service', 'forward',
                          'unforward', 'stop-service', 'stopped']
    asyncio.run(check())


class CommandMachine(AwsSsmMixin):
    id = 'i-00000000000000000'
    runas_user = 'root'

    def __init__(self, client):
        self.client = client

    async def _ssm_client(self):
        return self.client


@pytest.fixture
def command_machine():
    client = boto3.client('ssm', region_name='us-east-1',
                          aws_access_key_id='testing', aws_secret_access_key='testing')
    with Stubber(client) as stub:
        yield CommandMachine(client), stub
        stub.assert_no_pending_responses()


def queue_command(stub, machine, script, *, code=0, stdout='', stderr=''):  # pylint: disable=too-many-arguments
    cid = '00000000-0000-0000-0000-000000000000'
    stub.add_response('send_command', {'Command': {'CommandId': cid}}, {
        'InstanceIds': [machine.id], 'DocumentName': 'AWS-RunShellScript',
        'Parameters': {'commands': [script], 'executionTimeout': ['3600']}})
    stub.add_response('get_command_invocation', {
        'CommandId': cid, 'InstanceId': machine.id,
        'Status': 'Success' if code == 0 else 'Failed', 'ResponseCode': code,
        'StandardOutputContent': stdout, 'StandardErrorContent': stderr},
        {'CommandId': cid, 'InstanceId': machine.id})


def test_command_arguments_and_result(command_machine):
    machine, stub = command_machine
    queue_command(stub, machine, "cd / && exec printf %s 'a b; $(false)' /tmp/file", stdout='a b; $(false)')
    result = asyncio.run(machine.run_command('printf', '%s', 'a b; $(false)', Path('/tmp/file')))
    assert str(result) == 'a b; $(false)'
    assert bytes(result) == result.stdout
    assert result.stderr == b'' and result.exit_code == 0


def test_user_selection(command_machine):
    machine, stub = command_machine
    queue_command(stub, machine, "cd / && exec runuser -u nobody -- sh -c 'id -un'", stdout='nobody\n')
    assert str(asyncio.run(machine.run_command('id', '-un', _user='nobody'))) == 'nobody\n'


def test_failure_uses_sh_exception(command_machine):
    machine, stub = command_machine
    queue_command(stub, machine, 'cd / && exec false', code=3, stderr='failure')
    with pytest.raises(sh.ErrorReturnCode_3) as error:
        asyncio.run(machine.run_command('false'))
    assert error.value.stderr == b'failure'


@pytest.mark.parametrize('kwargs', [
    {'_fg': True}, {'_fg': False}, {'_in': 'secret'}, {'_out': '/tmp/output'}, {'_bg_exc': False}])
def test_unsupported_options_fail_before_aws(command_machine, kwargs):
    machine, _ = command_machine
    with pytest.raises(TypeError, match='Unsupported SSM'):
        asyncio.run(machine.run_command('true', **kwargs))


@pytest.mark.parametrize('bg', [True, False])
def test_bg_still_waits_for_completion(command_machine, bg):
    machine, stub = command_machine
    queue_command(stub, machine, 'cd / && exec true')
    assert asyncio.run(machine.run_command('true', _bg=bg)).exit_code == 0


@pytest.mark.parametrize('stdout,stderr', [
    ('x' * 24000, ''), ('', 'x' * 8000), ('é' * 12000, ''),
    ('literal output truncated text', ''), ('--output truncated--', ''),
])
@pytest.mark.parametrize('code', [0, 3])
def test_ssm_output_is_preserved(command_machine, stdout, stderr, code):
    machine, stub = command_machine
    queue_command(stub, machine, 'cd / && exec true',
                  code=code, stdout=stdout, stderr=stderr)
    if code:
        with pytest.raises(sh.ErrorReturnCode_3) as error:
            asyncio.run(machine.run_command('true'))
        result = error.value
    else:
        result = asyncio.run(machine.run_command('true'))
    assert result.stdout == stdout.encode()
    assert result.stderr == stderr.encode()


@pytest.mark.parametrize('path', [
    'relative.sock', '/tmp/a\x00b', '/tmp/a\nb', '/tmp/a\rb',
    '/tmp/a\vb', '/tmp/a\x1bb', '/' + 'a' * 108,
])
def test_invalid_socket_path_fails_before_aws(command_machine, path):
    machine, _ = command_machine
    async def check():
        with pytest.raises(ValueError):
            async with machine.socket_forward(path):
                pass
    asyncio.run(check())


def test_result_text():
    result = SsmCommandResult(b'hello\n', b'', 0)
    assert str(result) == 'hello\n'



def test_cloud_init_plugin_registration():
    from carthage.cloud_init import generate_cloud_init_cloud_config
    async def check():
        injector = base_injector.claim('ssm cloud-init contract')
        try:
            class Layout(CarthageLayout):
                layout_name = 'ssm-cloud-init-test'
                class vm(MachineModel):
                    cloud_init = True
                    add_provider(DebianLikeAwsSsmInstaller)
                    add_provider(InjectionKey(CloudInitPlugin, name='ssh_keys'), dependency_quote(None))
            layout = await injector(AsyncInjector)(Layout)
            config = await layout.vm.injector(AsyncInjector)(generate_cloud_init_cloud_config)
            assert config.user_data['runcmd'] == [['/usr/local/sbin/carthage-install-aws-ssm']]
            assert 'socat' in config.user_data['packages']
            assert 'ssh_authorized_keys' not in config.user_data
        finally:
            injector.close()
    asyncio.run(check())


def test_cloud_config_preserves_existing_entries():
    config = CloudInitConfig()
    config.user_data.update({
        'packages': ['existing'],
        'write_files': [{'path': '/existing', 'content': 'keep'}],
        'runcmd': [['echo', 'keep']],
        'ssh_authorized_keys': ['existing-key'],
        'disable_root': False,
    })
    injector = base_injector.claim('ssm installer test')
    plugin = injector(DebianLikeAwsSsmInstaller)
    asyncio.run(plugin.apply(config))
    assert plugin.default_class_injection_key() == InjectionKey(CloudInitPlugin, name='aws_ssm')
    assert config.user_data['packages'] == [
        'existing', 'socat', 'openssl', 'openssh-sftp-server', 'curl', 'ca-certificates',
    ]
    assert config.user_data['write_files'][0] == {'path': '/existing', 'content': 'keep'}
    script = config.user_data['write_files'][1]
    assert script['permissions'] == '0700'
    assert script['owner'] == 'root:root'
    assert script['content'] == _INSTALLER
    assert config.user_data['runcmd'] == [['echo', 'keep'], [script['path']]]
    assert config.user_data['ssh_authorized_keys'] == ['existing-key']
    assert config.user_data['disable_root'] is False
    injector.close()


def test_empty_cloud_config():
    config = CloudInitConfig()
    injector = base_injector.claim('ssm installer test')
    asyncio.run(injector(DebianLikeAwsSsmInstaller).apply(config))
    injector.close()
    assert len(config.user_data['write_files']) == 1
    assert len(config.user_data['runcmd']) == 1
    assert 'ssh_authorized_keys' not in config.user_data


@pytest.fixture
def run_installer(tmp_path):
    commands = tmp_path / 'bin'
    commands.mkdir()
    log = tmp_path / 'commands'
    stub = '''#!/bin/sh
name=${0##*/}
printf '%s %s\\n' "$name" "$*" >> "$COMMAND_LOG"
case "$name" in
    snap) if [ "$1" = list ]; then [ "$INSTALLED" = snap ]; fi ;;
    dpkg-query) [ "$INSTALLED" = deb ] && printf 'install ok installed' ;;
    dpkg) if [ "$1" = --print-architecture ]; then printf '%s' "$ARCH"; fi ;;
esac
'''
    for name in ('snap', 'dpkg-query', 'dpkg', 'systemctl', 'curl', 'apt-get'):
        executable = commands / name
        executable.write_text(stub)
        executable.chmod(0o700)

    def run(distro='debian', installed='none', arch='amd64'):
        release = tmp_path / 'os-release'
        release.write_text(f'ID={distro}\n')
        script = _INSTALLER.replace('. /etc/os-release', f'. "{release}"')
        result = subprocess.run(
            ['/bin/sh', '-c', script], text=True, capture_output=True, check=False,
            env={**os.environ, 'PATH': f'{commands}:/usr/bin:/bin',
                 'COMMAND_LOG': str(log), 'INSTALLED': installed, 'ARCH': arch,
                 'TMPDIR': str(tmp_path)},
        )
        return result, log.read_text() if log.exists() else ''
    return run


@pytest.mark.parametrize('distro', ['debian', 'ubuntu'])
@pytest.mark.parametrize('installed', ['snap', 'deb'])
def test_preserves_installed_agent(run_installer, distro, installed):
    result, log = run_installer(distro, installed)
    assert result.returncode == 0, result.stderr
    assert 'curl ' not in log
    assert 'apt-get ' not in log
    assert 'snap install' not in log
    assert 'dpkg -i' not in log
    if installed == 'snap':
        assert 'snap start --enable amazon-ssm-agent' in log
    else:
        assert 'systemctl enable --now amazon-ssm-agent.service' in log


def test_fresh_ubuntu_uses_snap(run_installer):
    result, log = run_installer('ubuntu')
    assert result.returncode == 0, result.stderr
    assert 'apt-get install -y snapd' in log
    assert 'systemctl enable --now snapd.socket' in log
    assert 'snap install amazon-ssm-agent --classic' in log
    assert 'snap start --enable amazon-ssm-agent' in log
    assert 'curl ' not in log


@pytest.mark.parametrize('arch', ['amd64', 'arm64'])
def test_fresh_debian_uses_arch_specific_deb(run_installer, arch):
    result, log = run_installer(arch=arch)
    assert result.returncode == 0, result.stderr
    assert f'/latest/debian_{arch}/amazon-ssm-agent.deb' in log
    assert 'curl --fail --show-error --silent --location https://' in log
    assert 'dpkg -i ' in log
    assert 'systemctl enable --now amazon-ssm-agent.service' in log
    assert 'snap install' not in log


@pytest.mark.parametrize('distro,arch', [('fedora', 'amd64'), ('debian', 'riscv64')])
def test_unsupported_platform_fails_without_install(run_installer, distro, arch):
    result, log = run_installer(distro, arch=arch)
    assert result.returncode != 0
    assert 'curl ' not in log
    assert 'dpkg -i' not in log
    assert 'apt-get ' not in log
    assert 'systemctl ' not in log



@pytest.fixture
def ssm_live_layout(request):
    plugin = base_injector(ConfigLayout).aws.ssm_session_manager_plugin
    if shutil.which(plugin) is None:
        pytest.skip(f'requires controller session-manager plugin: {plugin}')
    # Resolve the AWS-initializing fixture only after checking local prerequisites.
    return request.getfixturevalue('carthage_layout')


@pytest.mark.parametrize('plugin,available', [
    ('session-manager-plugin', False),
    ('session-manager-plugin', True),
    ('/custom/session-manager-plugin', True),
    ('/missing/session-manager-plugin', False),
])
def test_ssm_live_layout_prerequisite(monkeypatch, plugin, available):
    from types import SimpleNamespace
    from unittest.mock import Mock
    config = SimpleNamespace(aws=SimpleNamespace(ssm_session_manager_plugin=plugin))
    injector = Mock(return_value=config)
    monkeypatch.setitem(ssm_live_layout.__wrapped__.__globals__, 'base_injector', injector)
    which = Mock(return_value=plugin if available else None)
    monkeypatch.setattr(shutil, 'which', which)
    request = Mock()
    if available:
        assert ssm_live_layout.__wrapped__(request) is request.getfixturevalue.return_value
        request.getfixturevalue.assert_called_once_with('carthage_layout')
    else:
        with pytest.raises(pytest.skip.Exception, match='requires controller session-manager plugin'):
            ssm_live_layout.__wrapped__(request)
        request.getfixturevalue.assert_not_called()
    injector.assert_called_once_with(ConfigLayout)
    which.assert_called_once_with(plugin)


@pytest.mark.parametrize('distro,podman_user', [
    ('ubuntu', 'root'), ('debian', 'root'), ('debian', 'poduser')])
def test_live_ssm(ssm_live_layout, loop, distro, podman_user):
    loop.run_until_complete(exercise(ssm_live_layout, distro, podman_user))


async def exercise(carthage_layout, distro, podman_user):  # pylint: disable=too-many-statements
    connection = await carthage_layout.ainjector.get_instance_async(carthage_aws.AwsConnection)
    session = connection.connection
    ec2 = connection.client
    iam = session.client('iam', region_name=connection.region)
    name = 'carthage-ssm-test-' + uuid.uuid4().hex[:12]
    profile_name = await carthage_layout.ainjector.get_instance_async(
        InjectionKey('aws_iam_profile'))
    if not profile_name:
        raise RuntimeError('SSM tests require a preexisting aws_iam_profile provider')
    # Read only: runner credentials must not provision or mutate IAM resources.
    profile_info = iam.get_instance_profile(InstanceProfileName=profile_name)['InstanceProfile']
    assert len(profile_info['Roles']) == 1
    sg = machine = None
    iid = None
    injector = carthage_layout.injector.claim(name)
    try:
        cloud = CloudInitConfig()
        await injector(DebianLikeAwsSsmInstaller).apply(cloud)
        cloud.user_data.setdefault('runcmd', []).extend([
            ['systemctl', 'disable', '--now', 'ssh.service', 'ssh.socket'],
            ['shutdown', '-h', '+60']])

        if distro == 'ubuntu':
            owner, pattern = '099720109477', 'ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*'
        else:
            owner, pattern = carthage_aws.debian_ami_owner, 'debian-13-amd64-*'
        images = ec2.describe_images(Owners=[owner], Filters=[
            {'Name': 'name', 'Values': [pattern]},
            {'Name': 'state', 'Values': ['available']}])['Images']
        image = max(images, key=lambda i:i['CreationDate'])['ImageId']

        name_for_group = name
        class LiveLayout(CarthageLayout):
            layout_name = name

            class no_ingress(carthage_aws.AwsSecurityGroup):
                name = name_for_group
                ingress_rules = []

            class vm(MachineModel):
                name = name_for_group
                aws_instance_type = 't3.small'
                aws_user_data = '#cloud-config\n' + yaml.safe_dump(cloud.user_data)
                add_provider(machine_implementation_key, dependency_quote(AwsSsmVm))
                add_provider(InjectionKey('aws_ami'), image)
                add_provider(InjectionKey('aws_iam_profile'), profile_name)
                add_provider(InjectionKey('aws_key_name'), None)

                class net_config(NetworkConfigModel):
                    add('eth0', mac=None, net=carthage_layout.our_net,
                        aws_security_groups=[name_for_group])

        ainjector = injector(AsyncInjector)
        layout = await ainjector(LiveLayout)
        sg = await layout.ainjector.get_instance_async(
            InjectionKey(carthage_aws.AwsSecurityGroup, name=name, _ready=False))
        await sg.async_become_ready()
        print('Created security group', sg.id, flush=True)
        machine = await layout.vm.injector(AsyncInjector).get_instance_async(
            InjectionKey(Machine, _ready=False))
        try:
            await machine.async_become_ready()
            await machine.start_machine()
            await machine.ssh_online()
        finally:
            iid = machine.id
            print('Owned instance', iid, 'profile', profile_name, flush=True)
        instance = ec2.describe_instances(InstanceIds=[iid])['Reservations'][0]['Instances'][0]
        assert 'KeyName' not in instance
        assert not ec2.describe_security_groups(GroupIds=[sg.id])['SecurityGroups'][0]['IpPermissions']
        # Wait for cloud-init's helper installation without relying on SSH.
        await machine.run_command('cloud-init', 'status', '--wait')
        assert str(await machine.run_command('printf', '%s', 'a b; $(false)')) == 'a b; $(false)'
        assert str(await machine.run_command('id', '-un', _user='nobody')).strip() == 'nobody'
        ssh_status = await machine.run_command('sh', '-c', 'systemctl is-active ssh.service ssh.socket || true')
        assert str(ssh_status).splitlines() == ['inactive', 'inactive']
        with pytest.raises(sh.ErrorReturnCode_7):
            await machine.run_command('sh', '-c', 'exit 7')
        with pytest.raises(TypeError):
            await machine.run_command('true', _fg=True)
        data = bytes(range(256))*4096
        async with machine.filesystem_access() as root:
            (root/'tmp/ssm-root.bin').write_bytes(data)
            assert (root/'tmp/ssm-root.bin').read_bytes() == data
            assert str(await machine.run_command('stat','-c','%U','/tmp/ssm-root.bin')).strip() == 'root'
            async with machine.filesystem_access(user='nobody') as other:
                (other/'tmp/ssm-user.bin').write_bytes(data)
                assert str(await machine.run_command('stat','-c','%U','/tmp/ssm-user.bin')).strip() == 'nobody'
            assert root.is_mount()
        assert not root.exists()
        async with machine.command_stream(['cat'], user='nobody') as stream:
            def stream_echo():
                payload = bytes(range(256)) * 64
                os.write(stream.write_fd, payload)
                output = b''
                while len(output) < len(payload):
                    chunk = os.read(stream.read_fd, len(payload) - len(output))
                    if not chunk:
                        break
                    output += chunk
                assert output == payload
            await asyncio.wait_for(asyncio.to_thread(stream_echo), 30)
        async with machine.socket_service(
                lambda path: ['socat', f'UNIX-LISTEN:{path},fork,mode=0600', 'EXEC:cat'],
                user='nobody') as local:
            assert local.stat().st_mode & 0o777 == 0o600
            def echo(n):
                payload = bytes(range(256))*64+bytes([n])
                with socket.socket(socket.AF_UNIX) as conn:
                    conn.settimeout(20)
                    conn.connect(str(local))
                    conn.sendall(payload)
                    output=b''
                    while len(output)<len(payload):
                        chunk=conn.recv(65536)
                        if not chunk:
                            break
                        output+=chunk
                    assert output==payload
            await asyncio.gather(*(asyncio.to_thread(echo,n) for n in range(8)))
        assert not local.exists()
        # Exercise the actual Podman consumer of socket_service and command_stream.
        from carthage.podman.container_host import RemotePodmanHost
        await machine.run_command('apt-get', 'update')
        await machine.run_command('env', 'DEBIAN_FRONTEND=noninteractive',
                                  'apt-get', 'install', '-y', 'podman', 'uidmap',
                                  'slirp4netns', 'fuse-overlayfs', 'dbus-user-session')
        if podman_user != 'root':
            await machine.run_command('useradd', '--create-home', '--shell', '/bin/bash', podman_user)
            await machine.run_command('loginctl', 'enable-linger', podman_user)
            uid = str(await machine.run_command('id', '-u', podman_user)).strip()
            await machine.run_command('systemctl', 'start', f'user@{uid}.service')
            assert str(await machine.run_command('stat', '-c', '%U', f'/run/user/{uid}')).strip() == podman_user
            assert str(await machine.run_command('id', '-un', _user=podman_user)).strip() == podman_user
        host = await machine.ainjector(RemotePodmanHost, machine=machine, user=podman_user)
        volume, container = name + '-volume', name + '-container'
        try:
            info = json.loads(str(await host.podman('info', '--format=json', _log=False)))
            assert info['host']['security']['rootless'] is (podman_user != 'root')
            await host.podman('volume', 'create', volume, _log=False)
            async with host.filesystem_access_volume(volume) as path:
                (path/'ssm-volume.bin').write_bytes(data)
                assert (path/'ssm-volume.bin').read_bytes() == data
            assert not path.exists()
            await host.podman('run', '-d', '--name', container,
                              '-v', volume + ':/volume', 'docker.io/library/debian:stable-slim',
                              'sleep', '900', _log=False)
            async with host.filesystem_access_container(container) as path:
                (path/'tmp/ssm-container.bin').write_bytes(data)
                assert (path/'tmp/ssm-container.bin').read_bytes() == data
            assert not path.exists()
            output = await host.podman('exec', container, 'sh', '-c',
                'cmp /tmp/ssm-container.bin /volume/ssm-volume.bin && printf podman-ssm-ok',
                _log=False)
            assert str(output) == 'podman-ssm-ok'
            print('Passed RemotePodmanHost API, running container, volume and container filesystem',
                  flush=True)
        finally:
            try:
                await host.podman('rm', '-f', '--ignore', container, _log=False)
                await host.podman('volume', 'rm', '-f', volume, _log=False)
            finally:
                await host.stop_container_host()
        # Every forwarding/mount context removed its guest helper directory.
        remaining = await machine.run_command('sh', '-c', 'find /run -maxdepth 1 -name "carthage-ssm-*" -print')
        assert not str(remaining).strip()
        print('Passed commands, users, cloud-init provisioning, nested mounts, concurrent sockets and relay cleanup',
              flush=True)
    finally:
        if machine and machine.mob:
            await machine.delete()
            if iid:
                instance = ec2.describe_instances(InstanceIds=[iid])['Reservations'][0]['Instances'][0]
                assert instance['State']['Name'] == 'terminated'
                print('Terminated', iid, flush=True)
        if sg and sg.mob:
            sg_id = sg.id
            await sg.delete()
            assert not ec2.describe_security_groups(Filters=[{'Name':'group-name','Values':[name]}])['SecurityGroups']
            print('Deleted security group', sg_id, flush=True)
        injector.close()

        print('Temporary AWS resources deleted', flush=True)
