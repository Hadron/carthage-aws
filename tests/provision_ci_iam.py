#!/usr/bin/env python3
# Copyright (C) 2026 Hadron Industries, Inc.
# SPDX-License-Identifier: LGPL-3.0-or-later
"""Replace a CI user's permissions; never modify its authentication credentials.

Plan is the default. Apply requires an exact account confirmation and a new
snapshot path. Group membership is removed only with --remove-groups; group
policies themselves are never edited. Existing boundaries are preserved.
"""
import argparse
import json
import os
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

__all__ = []
POLICY_NAME = 'CarthageCiTests'
ROLE_NAME = 'carthage-ci-ssm-guest'


def runner_policy(role_arn, profile_arn):
    """Return the runner's complete identity policy, without IAM provisioning."""
    return {'Version': '2012-10-17', 'Statement': [
        {'Effect': 'Allow', 'Action': ['ec2:*', 'ssm:*'], 'Resource': '*'},
        {'Effect': 'Allow', 'Action': 'iam:PassRole', 'Resource': role_arn,
         'Condition': {'StringEquals': {'iam:PassedToService': 'ec2.amazonaws.com'}}},
        {'Effect': 'Allow', 'Action': 'iam:GetInstanceProfile', 'Resource': profile_arn},
        {'Effect': 'Allow', 'Action': 'iam:GetRole', 'Resource': role_arn}]}


def items(iam, operation, key, **kwargs):
    """Collect all IAM paginator pages."""
    return [item for page in iam.get_paginator(operation).paginate(**kwargs)
            for item in page[key]]


def managed_document(iam, arn):
    """Read the effective version of a managed policy."""
    policy = iam.get_policy(PolicyArn=arn)['Policy']
    return iam.get_policy_version(PolicyArn=arn, VersionId=policy['DefaultVersionId'])['PolicyVersion']['Document']


def snapshot(iam, username):
    """Inventory direct, inherited and boundary permissions (no credentials)."""
    user = iam.get_user(UserName=username)['User']
    attached = items(iam, 'list_attached_user_policies', 'AttachedPolicies', UserName=username)
    inline = {name: iam.get_user_policy(UserName=username, PolicyName=name)['PolicyDocument']
              for name in items(iam, 'list_user_policies', 'PolicyNames', UserName=username)}
    groups = []
    for group in items(iam, 'list_groups_for_user', 'Groups', UserName=username):
        name = group['GroupName']
        policies = items(iam, 'list_attached_group_policies', 'AttachedPolicies', GroupName=name)
        groups.append({'name': name, 'attached': policies,
                       'managed_documents': {p['PolicyArn']: managed_document(iam, p['PolicyArn']) for p in policies},
                       'inline': {p: iam.get_group_policy(GroupName=name, PolicyName=p)['PolicyDocument']
                                  for p in items(iam, 'list_group_policies', 'PolicyNames', GroupName=name)}})
    boundary = user.get('PermissionsBoundary')
    return {'user': user, 'attached': attached, 'inline': inline, 'groups': groups,
            'managed_documents': {p['PolicyArn']: managed_document(iam, p['PolicyArn']) for p in attached},
            'boundary_document': managed_document(iam, boundary['PermissionsBoundaryArn']) if boundary else None}


def optional(iam, operation, key, **kwargs):
    """Return None only for IAM's explicit NoSuchEntity response."""
    try:
        return getattr(iam, operation)(**kwargs)[key]
    except ClientError as error:
        if error.response['Error']['Code'] != 'NoSuchEntity':
            raise
        return None


def provision(iam, username, role_name, partition, account, apply=False,
              confirm_account=None, snapshot_path=None, remove_groups=False):
    """Inspect before writes, fail closed on shared profiles and group membership."""
    # The complete replacement transaction keeps its inspected state together.
    # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-branches,too-many-statements
    before = snapshot(iam, username)
    role = optional(iam, 'get_role', 'Role', RoleName=role_name)
    profile = optional(iam, 'get_instance_profile', 'InstanceProfile', InstanceProfileName=role_name)
    if profile and any(r['RoleName'] != role_name for r in profile['Roles']):
        raise ValueError('Existing instance profile contains another role; refusing replacement')
    role_arn = f'arn:{partition}:iam::{account}:role/{role_name}'
    profile_arn = f'arn:{partition}:iam::{account}:instance-profile/{role_name}'
    if role and role['Arn'] != role_arn:
        raise ValueError('Existing role path differs; select another dedicated role name')
    if profile and profile['Arn'] != profile_arn:
        raise ValueError('Existing profile path differs; select another dedicated profile name')
    core = f'arn:{partition}:iam::aws:policy/AmazonSSMManagedInstanceCore'
    if role:
        role_policies = items(iam, 'list_attached_role_policies', 'AttachedPolicies', RoleName=role_name)
        role_inline = items(iam, 'list_role_policies', 'PolicyNames', RoleName=role_name)
        profiles = items(iam, 'list_instance_profiles_for_role', 'InstanceProfiles', RoleName=role_name)
        if (any(p['PolicyArn'] != core for p in role_policies) or role_inline
                or any(p['InstanceProfileName'] != role_name for p in profiles)
                or role.get('PermissionsBoundary')):
            raise ValueError('Existing role has other permissions, profiles or boundary; refusing shared-role mutation')
    trust = {'Version': '2012-10-17', 'Statement': [{'Effect': 'Allow',
             'Principal': {'Service': 'ec2.amazonaws.com'}, 'Action': 'sts:AssumeRole'}]}
    desired = runner_policy(role_arn, profile_arn)
    plan = {'account': account, 'user': before['user']['Arn'], 'role': role_arn,
            'profile': profile_arn, 'remove_direct_managed': before['attached'],
            'replace_inline': list(before['inline']), 'remove_groups': [g['name'] for g in before['groups']],
            'boundary_preserved': before['user'].get('PermissionsBoundary'), 'policy': desired}
    print(json.dumps(plan, indent=2))
    if not apply:
        return plan
    if confirm_account != account or not snapshot_path:
        raise ValueError('Apply requires --confirm-account matching STS and --snapshot')
    if before['groups'] and not remove_groups:
        raise ValueError('Inherited permissions remain: explicitly pass --remove-groups to remove membership')
    # Exclusive creation prevents accidentally overwriting the recovery inventory.
    path = Path(snapshot_path)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as output:
        json.dump({'permissions': before, 'role': role, 'profile': profile}, output,
                  indent=2, default=str)
    if role:
        iam.update_assume_role_policy(RoleName=role_name, PolicyDocument=json.dumps(trust))
    else:
        iam.create_role(RoleName=role_name, AssumeRolePolicyDocument=json.dumps(trust))

    iam.attach_role_policy(RoleName=role_name, PolicyArn=core)
    if not profile:
        iam.create_instance_profile(InstanceProfileName=role_name)
    if not profile or not profile['Roles']:
        iam.add_role_to_instance_profile(InstanceProfileName=role_name, RoleName=role_name)
    for policy in before['attached']:
        iam.detach_user_policy(UserName=username, PolicyArn=policy['PolicyArn'])
    for name in before['inline']:
        if name != POLICY_NAME:
            iam.delete_user_policy(UserName=username, PolicyName=name)
    for group in before['groups']:
        iam.remove_user_from_group(UserName=username, GroupName=group['name'])
    iam.put_user_policy(UserName=username, PolicyName=POLICY_NAME, PolicyDocument=json.dumps(desired))
    after = snapshot(iam, username)
    assert not after['attached'] and not after['groups']
    assert after['inline'] == {POLICY_NAME: desired}
    actual_role = iam.get_role(RoleName=role_name)['Role']
    assert actual_role['AssumeRolePolicyDocument'] == trust
    policies = items(iam, 'list_attached_role_policies', 'AttachedPolicies', RoleName=role_name)
    assert [p['PolicyArn'] for p in policies] == [core]
    assert not items(iam, 'list_role_policies', 'PolicyNames', RoleName=role_name)
    verified_profile = iam.get_instance_profile(InstanceProfileName=role_name)['InstanceProfile']
    assert [r['Arn'] for r in verified_profile['Roles']] == [role_arn]
    print('Verified user permissions, role trust, managed policy and instance profile.')
    return plan


def main():
    """Run a read-only plan unless apply and account confirmation are supplied."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('username')
    parser.add_argument('--admin-profile', required=True)
    parser.add_argument('--role-name', default=ROLE_NAME)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--confirm-account')
    parser.add_argument('--snapshot')
    parser.add_argument('--remove-groups', action='store_true')
    args = parser.parse_args()
    session = boto3.Session(profile_name=args.admin_profile)
    identity = session.client('sts').get_caller_identity()
    provision(session.client('iam'), args.username, args.role_name,
              identity['Arn'].split(':')[1], identity['Account'], args.apply,
              args.confirm_account, args.snapshot, args.remove_groups)


if __name__ == '__main__':
    main()
