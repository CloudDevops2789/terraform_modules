#!/usr/bin/python
# -*- coding: utf-8 -*-

DOCUMENTATION = r'''
---
module: ssm_helper_run_check
short_description: Verify privileged SSM Run Command execution on a Linux helper
description:
  - Executes a fixed, non-destructive identity check using AWS-RunShellScript.
  - Verifies Linux execution as root.
  - Returns the SSM command ID for audit and troubleshooting.
options:
  instance_id:
    type: str
    required: true
  region:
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
- name: Verify SSM execution on recovery helper
  ire_platform.aws.ssm_helper_run_check:
    instance_id: "{{ recovered_helper_instance_id }}"
    region: "{{ assume_role_aws_auth.region }}"
    access_key: "{{ assume_role_aws_auth.access_key }}"
    secret_key: "{{ assume_role_aws_auth.secret_key }}"
    session_token: "{{ assume_role_aws_auth.session_token }}"
'''

RETURN = r'''
command_id:
  description: SSM Run Command identifier.
  returned: when submitted
  type: str
verified:
  description: Whether Linux root execution succeeded.
  returned: always
  type: bool
status:
  description: Final SSM invocation status.
  returned: always
  type: str
'''

import time

from ansible.module_utils.basic import AnsibleModule


MARKER = "IRE_SSM_HELPER_ROOT_CHECK_PASSED"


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

    if module.check_mode:
        module.exit_json(
            changed=False,
            verified=False,
            status="SkippedCheckMode",
        )

    try:
        import boto3
        from botocore.exceptions import BotoCoreError, ClientError
    except ImportError:
        module.fail_json(
            msg="boto3 and botocore are required in the AAP execution environment"
        )

    p = module.params

    try:
        client = boto3.client(
            "ssm",
            region_name=p["region"],
            aws_access_key_id=p["access_key"],
            aws_secret_access_key=p["secret_key"],
            aws_session_token=p["session_token"],
        )

        response = client.send_command(
            InstanceIds=[p["instance_id"]],
            DocumentName="AWS-RunShellScript",
            Comment="IRE approved recovery helper privilege check",
            TimeoutSeconds=60,
            Parameters={
                "commands": [
                    "set -eu",
                    'test "$(id -u)" -eq 0',
                    'test "$(whoami)" = root',
                    'test "$(uname -s)" = Linux',
                    'printf "IRE_SSM_HELPER_ROOT_CHECK_PASSED\\n"',
                ],
                "executionTimeout": ["60"],
            },
        )
    except (BotoCoreError, ClientError) as exc:
        module.fail_json(
            msg="SSM helper command submission failed",
            error_type=type(exc).__name__,
            changed=False,
        )

    command_id = response["Command"]["CommandId"]
    deadline = time.monotonic() + 150
    status = "Pending"
    last_error = ""

    while time.monotonic() < deadline:
        try:
            result = client.get_command_invocation(
                CommandId=command_id,
                InstanceId=p["instance_id"],
            )
        except client.exceptions.InvocationDoesNotExist:
            time.sleep(5)
            continue
        except (BotoCoreError, ClientError) as exc:
            last_error = type(exc).__name__
            break

        status = result.get("Status", "Unknown")

        if status == "Success":
            output = result.get("StandardOutputContent", "")
            lines = [line.strip() for line in output.splitlines()]
            verified = (
                result.get("ResponseCode") == 0
                and MARKER in lines
            )

            if not verified:
                module.fail_json(
                    msg="SSM command succeeded but privilege proof is missing",
                    command_id=command_id,
                    status=status,
                    verified=False,
                    changed=True,
                )

            module.exit_json(
                changed=True,
                command_id=command_id,
                status=status,
                verified=True,
                effective_user="root",
                operating_system="Linux",
            )

        if status in (
            "Failed",
            "Cancelled",
            "TimedOut",
            "Cancelling",
        ):
            break

        time.sleep(5)

    module.fail_json(
        msg="SSM helper execution did not complete successfully",
        command_id=command_id,
        status=status,
        error_type=last_error,
        verified=False,
        changed=True,
    )


if __name__ == "__main__":
    main()
