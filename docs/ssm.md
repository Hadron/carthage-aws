# EC2 access through Session Manager

`AwsSsmVm` combines `AwsSsmMixin` with `AwsVm`. Alternatively put
`AwsSsmMixin` before `AwsVm` in your machine implementation's bases. It does
not use guest SSH credentials or require an inbound SSH rule. Select it in a
machine model with `add_provider(machine_implementation_key,
dependency_quote(AwsSsmVm))`.

## Preparing the guest

Either use a prepared AMI or, with `cloud_init = True`, register
`DebianLikeAwsSsmInstaller` as a cloud-init provider on the machine model:

```python
class server(MachineModel):
    cloud_init = True
    add_provider(machine_implementation_key, dependency_quote(AwsSsmVm))
    add_provider(DebianLikeAwsSsmInstaller)
    add_provider(InjectionKey(CloudInitPlugin, name='ssh_keys'), dependency_quote(None))
```

This plugin is opt-in. It preserves an existing snap/deb agent, uses snap for
new Ubuntu installations and AWS's deb for Debian, enables the agent, and
installs the transport helpers. It does not add SSH keys or disable SSH. The
example masks the inherited SSH authorized-keys cloud-init plugin using
`dependency_quote(None)` so no Carthage SSH credentials are provisioned.
A concrete `CloudInitConfig` bypasses cloud-init
plugins: apply the installer explicitly when constructing such a config.

The layout must supply an appropriate `aws_iam_profile` instance-profile name
and guest network connectivity to SSM/ssmmessages. Agent/helper installation
also needs access to the package sources (and Ubuntu's snap service). The
mixin does not create IAM roles, policies, profiles, endpoints or security
rules. No activation code or hybrid registration is needed for an EC2 instance
with an appropriate instance profile.

Prepared images must have an enabled SSM agent, socat built with OpenSSL
support, openssl, an OpenSSH SFTP server, systemd, and runuser. Controller
requirements are Session Manager plugin, socat with OpenSSL, openssl, sshfs,
and fusermount3. The plugin executable defaults to `session-manager-plugin`
on PATH; administrators can set `aws.ssm_session_manager_plugin` through
Carthage's `ConfigSchema` configuration. No software is automatically
installed on the controller.

## Operations and limits

- `await machine.run_command(*args, _user=None, _bg=True)` quotes arguments,
  defaults to `runas_user`, and waits for completion. `_bg=False` also waits
  for completion. This is SSM Run Command, not an interactive terminal.
- `_fg` and other sh options, including `_in`, callbacks, and redirections,
  currently raise `TypeError`. Podman and Ansible integration are not included.
- Results expose byte-valued `stdout`, `stderr`, `exit_code`, `str(result)` and
  `bytes(result)`. SSM supplies text output; this is not a binary stdout channel.
  Command errors raise the corresponding `sh.ErrorReturnCode`. Large inline
  output is rejected conservatively at SSM's output limits, not silently
  treated as complete. Commands have a one-hour execution bound.
- `ssh_online` waits for SSM command execution and the existing
  `ssh_online_command`. It never probes SSH.
- `async with machine.filesystem_access(user=None) as path` yields a live
  sshfs view of `/`, served as the selected guest user. Nested accesses have
  separate mounts, including accesses for different users. Unmount cleanup
  never recursively removes a mounted directory.
- `async with machine.socket_forward('/remote/socket', user=None) as path`
  yields a private local Unix stream listener. Concurrent connections each
  get their own authenticated connection and remote Unix socket. This does
  not forward ancillary messages, file descriptors or original peer identity.

The data path is local socat TLS -> SSM TCP port forwarding -> guest socat TLS
-> Unix socket or fresh SFTP process. Guest TCP is loopback-only and requires
a lease-specific client certificate; the controller verifies the guest
certificate as well. Private keys are generated independently at each end
and are not sent through SSM commands. Public certificates cross the command
channel. SSM command parameters/output may be logged; do not put secrets in
ordinary command arguments.

Helpers are context-scoped, support multiple simultaneous connections, and
are terminated with their process groups. A guest systemd service bounds an
abandoned relay to one hour. After directional EOF, socat gives the reverse
direction 60 seconds to finish. There is no transparent replay/reconnect of
established streams, no unlimited half-close guarantee, and no renewable
lease yet. A lost controller can leave its private guest runtime directory
until reboot; the relay still expires. Root/selected guest user and the
controller user are inside the trust boundary.

The first milestone deliberately does not adapt RemotePodmanHost or Ansible.
Podman mount-namespace visibility still needs a dedicated design, and Ansible
connection overrides versus an inventory plugin remain open.

## Verification

Offline tests:

```
PYTHONPATH=. pytest-3 -q tests/test_ssm.py -k 'not live'
```

The Ubuntu 24.04 and Debian 13 integration tests use the normal
`carthage_layout` fixture: its `AwsConnection` supplies credentials and region,
and `our_net` supplies the subnet in the configured test VPC. They run as part
of the ordinary suite, without a separate profile or opt-in flag. Each creates
an SSM-only role/profile, an ingress-free security group, and an instance,
then removes them in `finally`. They cover commands, effective users,
provisioning (including agent installation on Debian), nested filesystem
mounts, concurrent sockets with a non-ASCII path, and relay cleanup.

Run through the same configuration as the other AWS tests, for example:

```
PYTHONPATH=. pytest-3 --carthage-config=test.yml -s tests/test_ssm.py
```

`make check` uses `.github/test_config.yml`, including its existing environment
variable overrides for CI credentials or `CARTHAGE_TEST_AWS_PROFILE`.
`test.yml` is a local secret-bearing configuration and must not be committed.
If the Session Manager plugin is not on PATH, configure its executable with
`aws.ssm_session_manager_plugin` in the same Carthage configuration.

Integration tests incur AWS charges. In addition to the suite's existing
permissions they need SSM command/session access and IAM role/profile creation,
policy attachment, role passing, and cleanup. The CI account's IAM permissions
must be updated before these tests can run there. Guest automatic termination
is only a backstop; IAM and security-group cleanup still needs the test's
normal cleanup to run.
