"""Optional cloud-init bootstrap for Debian/Ubuntu guests using AWS SSM."""

from carthage.cloud_init import CloudInitConfig, CloudInitPlugin


_INSTALLER_PATH = '/usr/local/sbin/carthage-install-aws-ssm'
_INSTALLER = r'''#!/bin/sh
set -eu
. /etc/os-release
case "$ID" in
    debian|ubuntu) ;;
    *) echo "AWS SSM bootstrap requires Debian or Ubuntu" >&2; exit 1 ;;
esac

# Keep the image's existing packaging choice, including on Ubuntu images
# that already carry the deb rather than the snap.
if command -v snap >/dev/null 2>&1 && snap list amazon-ssm-agent >/dev/null 2>&1; then
    snap start --enable amazon-ssm-agent
elif [ "$(dpkg-query -W -f='${Status}' amazon-ssm-agent 2>/dev/null || :)" = 'install ok installed' ]; then
    systemctl enable --now amazon-ssm-agent.service
elif [ "$ID" = ubuntu ]; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update
    apt-get install -y snapd
    systemctl enable --now snapd.socket
    snap install amazon-ssm-agent --classic
    snap start --enable amazon-ssm-agent
else
    case "$(dpkg --print-architecture)" in
        amd64) arch=amd64 ;;
        arm64) arch=arm64 ;;
        *) echo "Unsupported AWS SSM Debian architecture" >&2; exit 1 ;;
    esac
    workdir=$(mktemp -d)
    trap 'rm -rf "$workdir"' EXIT HUP INT TERM
    curl --fail --show-error --silent --location \
        "https://s3.amazonaws.com/ec2-downloads-windows/SSMAgent/latest/debian_${arch}/amazon-ssm-agent.deb" \
        --output "$workdir/amazon-ssm-agent.deb"
    dpkg -i "$workdir/amazon-ssm-agent.deb"
    systemctl enable --now amazon-ssm-agent.service
fi
'''


class DebianLikeAwsSsmInstaller(CloudInitPlugin):
    """Select explicitly as a layout provider to bootstrap SSM guest tools.

    This plugin does not change SSH access or configure IAM. The instance
    profile and network access required by SSM remain layout responsibilities.
    """

    name = 'aws_ssm'

    async def apply(self, config: CloudInitConfig):
        config.user_data.setdefault('packages', []).extend([
            'socat', 'openssl', 'openssh-sftp-server', 'curl', 'ca-certificates',
        ])
        config.user_data.setdefault('write_files', []).append({
            'path': _INSTALLER_PATH,
            'owner': 'root:root',
            'permissions': '0700',
            'content': _INSTALLER,
        })
        config.user_data.setdefault('runcmd', []).append([_INSTALLER_PATH])
