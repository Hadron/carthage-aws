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
from carthage_aws.ssm import AwsSsmMixin, SsmCommandResult, _create_resource, _socat_quote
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
            finally:
                release_thread.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            stub.assert_no_pending_responses()
    asyncio.run(check())


@pytest.mark.skipif(shutil.which('socat') is None, reason='requires controller socat')
@pytest.mark.parametrize('filename', ['café.sock', 'a : , " \\.sock'])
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


def test_truncation_is_not_silently_successful(command_machine):
    machine, stub = command_machine
    queue_command(stub, machine, 'cd / && exec true', stdout='x'*24000)
    with pytest.raises(RuntimeError, match='truncated'):
        asyncio.run(machine.run_command('true'))


def test_invalid_socket_path_fails_before_aws(command_machine):
    machine, _ = command_machine
    async def check():
        with pytest.raises(ValueError, match='absolute'):
            async with machine.socket_forward('relative.sock'):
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
