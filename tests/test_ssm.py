# Copyright (C) 2026, Hadron Industries, Inc.
# Carthage is free software; you can redistribute it and/or modify
# it under the terms of the GNU Lesser General Public License version 3
# as published by the Free Software Foundation. It is distributed
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the file
# LICENSE for details.
"""SSM protocol/provisioning tests and integration with the normal AWS test layout."""
# pytest fixtures intentionally share their names with test arguments.
# pylint: disable=redefined-outer-name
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
from carthage.machine import Machine
from carthage.modeling import CarthageLayout, MachineModel, machine_implementation_key
from carthage.cloud_init import CloudInitConfig, CloudInitPlugin
import carthage_aws
from carthage_aws import AwsSsmVm
from carthage_aws.ssm import (
    AwsSsmMixin, SsmCommandResult, _create_resource, _socat_quote,
    _pending_cleanup, _cleanup, _ssm_session, _local, _start_session_plugin,
)
from carthage_aws.ssm_cloud_init import DebianLikeAwsSsmInstaller, _INSTALLER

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



@pytest.mark.parametrize('distro', ['ubuntu', 'debian'])
def test_live_ssm(carthage_layout, loop, distro):
    loop.run_until_complete(exercise(carthage_layout, distro))


async def exercise(carthage_layout, distro):  # pylint: disable=too-many-statements
    connection = await carthage_layout.ainjector.get_instance_async(carthage_aws.AwsConnection)
    session = connection.connection
    ec2 = connection.client
    iam, ssm = [session.client(service, region_name=connection.region) for service in ('iam', 'ssm')]
    subnet = await carthage_layout.our_net.access_by(carthage_aws.AwsSubnet, ready=True)
    name = 'carthage-ssm-test-' + uuid.uuid4().hex[:12]
    role = profile = attached = False
    sg = iid = None
    injector = carthage_layout.injector.claim(name)
    try:
        cloud = CloudInitConfig()
        await injector(DebianLikeAwsSsmInstaller).apply(cloud)
        cloud.user_data.setdefault('runcmd', []).extend([
            ['systemctl', 'disable', '--now', 'ssh.service', 'ssh.socket'],
            ['shutdown', '-h', '+60']])
        iam.create_role(RoleName=name, AssumeRolePolicyDocument=json.dumps({
            'Version': '2012-10-17', 'Statement': [{'Effect': 'Allow',
            'Principal': {'Service': 'ec2.amazonaws.com'}, 'Action': 'sts:AssumeRole'}]}))
        role = True
        iam.attach_role_policy(
            RoleName=name, PolicyArn='arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore')
        attached = True
        iam.create_instance_profile(InstanceProfileName=name)
        profile = True
        iam.add_role_to_instance_profile(InstanceProfileName=name, RoleName=name)
        sg = ec2.create_security_group(
            GroupName=name, Description='Temporary SSM live test, no ingress', VpcId=subnet.vpc.id)['GroupId']
        if distro == 'ubuntu':
            owner, pattern = '099720109477', 'ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*'
        else:
            owner, pattern = carthage_aws.debian_ami_owner, 'debian-13-amd64-*'
        images = ec2.describe_images(Owners=[owner], Filters=[
            {'Name': 'name', 'Values': [pattern]},
            {'Name': 'state', 'Values': ['available']}])['Images']
        image = max(images, key=lambda i:i['CreationDate'])['ImageId']
        await asyncio.sleep(12)
        result = ec2.run_instances(ImageId=image, InstanceType='t3.small', MinCount=1, MaxCount=1,
            IamInstanceProfile={'Name': name}, NetworkInterfaces=[{'DeviceIndex': 0,
            'SubnetId': subnet.id, 'AssociatePublicIpAddress': True, 'Groups': [sg]}],
            MetadataOptions={'HttpTokens': 'required'}, InstanceInitiatedShutdownBehavior='terminate',
            UserData='#cloud-config\n'+yaml.safe_dump(cloud.user_data),
            TagSpecifications=[{'ResourceType':'instance','Tags':[{'Key':'Name','Value':name}]}])
        iid = result['Instances'][0]['InstanceId']
        print('Created', iid, flush=True)
        for _ in range(120):
            status = ssm.describe_instance_information(
                Filters=[{'Key':'InstanceIds','Values':[iid]}])['InstanceInformationList']
            if status and status[0]['PingStatus'] == 'Online':
                break
            await asyncio.sleep(5)
        else: raise TimeoutError('SSM agent did not register')
        class LiveLayout(CarthageLayout):
            layout_name = name
            class vm(MachineModel):
                add_provider(machine_implementation_key, dependency_quote(AwsSsmVm))
                add_provider(InjectionKey('aws_id'), iid)
                add_provider(InjectionKey('aws_readonly'), True)
        ainjector = injector(AsyncInjector)
        layout = await ainjector(LiveLayout)
        machine = await layout.vm.injector(AsyncInjector).get_instance_async(Machine)
        await machine.is_machine_running()
        await machine.ssh_online()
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
        await machine.run_command('systemd-run','--unit='+name+'-echo','--uid=nobody',
            '--property=RuntimeMaxSec=600','socat','UNIX-LISTEN:/tmp/ssm-café.sock,fork,mode=0600','EXEC:cat')
        async with machine.socket_forward('/tmp/ssm-café.sock', user='nobody') as local:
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
        # Every forwarding/mount context removed its guest helper directory.
        remaining = await machine.run_command('sh', '-c', 'find /run -maxdepth 1 -name "carthage-ssm-*" -print')
        assert not str(remaining).strip()
        print('Passed commands, users, cloud-init provisioning, nested mounts, concurrent sockets and relay cleanup',
              flush=True)
    finally:
        injector.close()
        if iid:
            ec2.terminate_instances(InstanceIds=[iid])
            await asyncio.to_thread(ec2.get_waiter('instance_terminated').wait, InstanceIds=[iid])
            instance = ec2.describe_instances(InstanceIds=[iid])['Reservations'][0]['Instances'][0]
            assert instance['State']['Name'] == 'terminated'
            print('Terminated', iid, flush=True)
        if sg:
            ec2.delete_security_group(GroupId=sg)
            assert not ec2.describe_security_groups(Filters=[{'Name':'group-name','Values':[name]}])['SecurityGroups']
        if profile:
            iam.remove_role_from_instance_profile(InstanceProfileName=name,RoleName=name)
            iam.delete_instance_profile(InstanceProfileName=name)
        if attached:
            iam.detach_role_policy(RoleName=name, PolicyArn='arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore')
        if role:
            iam.delete_role(RoleName=name)
        print('Temporary AWS resources deleted', flush=True)
