#!/usr/bin/python
# -*- coding: utf-8 -*-

DOCUMENTATION = r'''
---
module: ssm_managed_node_info
short_description: Check an EC2 instance's SSM managed-node status
description:
  - Uses AWS Systems Manager DescribeInstanceInformation.
  - Read-only operation. Does not execute remote commands.
options:
  instance_id:
    description: EC2 instance ID to validate.
    type: str
    required: true
  region:
    description: AWS region.
    type: str
    required: true
  access_key:
    type: str
    required: true
    no_log: true
  secret_key:
    type: str
    required: true
    no_log: true
  session_token:
    type: str
    required: true
    no_log: true
author:
  - IRE Platform Engineering
'''

EXAMPLES = r'''
- name: Inspect helper SSM status
  ire_platform.aws.ssm_managed_node_info:
    instance_id: "{{ recovered_helper_instance_id }}"
    region: "{{ assume_role_aws_auth.region }}"
    access_key: "{{ assume_role_aws_auth.access_key }}"
    secret_key: "{{ assume_role_aws_auth.secret_key }}"
    session_token: "{{ assume_role_aws_auth.session_token }}"
'''

RETURN = r'''
registered:
  description: Whether the instance is registered with SSM.
  returned: always
  type: bool
online:
  description: Whether SSM reports PingStatus Online.
  returned: always
  type: bool
ping_status:
  description: SSM PingStatus or NotRegistered.
  returned: always
  type: str
instance_id:
  description: Queried EC2 instance ID.
  returned: always
  type: str
'''

from ansible.module_utils.basic import AnsibleModule


def main():
    module = AnsibleModule(
        argument_spec=dict(
            instance_id=dict(type='str', required=True),
            region=dict(type='str', required=True),
            access_key=dict(type='str', required=True, no_log=True),
            secret_key=dict(type='str', required=True, no_log=True),
            session_token=dict(type='str', required=True, no_log=True),
        ),
        supports_check_mode=True,
    )

    try:
        import boto3
        from botocore.exceptions import BotoCoreError, ClientError
    except ImportError:
        module.fail_json(
            msg='boto3 and botocore are required in the AAP execution environment'
        )

    params = module.params

    try:
        client = boto3.client(
            'ssm',
            region_name=params['region'],
            aws_access_key_id=params['access_key'],
            aws_secret_access_key=params['secret_key'],
            aws_session_token=params['session_token'],
        )

        matches = []
        paginator = client.get_paginator('describe_instance_information')

        for page in paginator.paginate(
            Filters=[
                {
                    'Key': 'InstanceIds',
                    'Values': [params['instance_id']],
                }
            ]
        ):
            matches.extend(
                item for item in page.get('InstanceInformationList', [])
                if item.get('InstanceId') == params['instance_id']
            )

    except (BotoCoreError, ClientError) as exc:
        module.fail_json(
            msg='Unable to query SSM managed-node status',
            error_type=type(exc).__name__,
        )

    if len(matches) > 1:
        module.fail_json(
            msg='Multiple SSM records returned for the requested instance'
        )

    registered = len(matches) == 1
    ping_status = (
        matches[0].get('PingStatus', 'Unknown')
        if registered else 'NotRegistered'
    )

    module.exit_json(
        changed=False,
        instance_id=params['instance_id'],
        registered=registered,
        online=ping_status == 'Online',
        ping_status=ping_status,
    )


if __name__ == '__main__':
    main()
