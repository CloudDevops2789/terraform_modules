#!/usr/bin/python
# -*- coding: utf-8 -*-

DOCUMENTATION = r'''
---
module: recovery_execution_lock
short_description: Manage exclusive IRE recovery execution ownership
description:
  - Atomically acquires persistent S3 execution ownership.
  - Scopes the lock to an AWS account, region and recovery operation.
  - Verifies the execution identity before lifecycle actions.
  - Does not automatically delete, expire or replace locks.
options:
  action:
    description: Read, acquire or verify an execution lock.
    type: str
    required: true
    choices: [read, acquire, verify]
  bucket:
    description: Approved S3 bucket containing recovery records.
    type: str
    required: true
  prefix:
    description: S3 prefix containing recovery operation records.
    type: str
    default: ire/recovery-operations
  operation_id:
    description: Stable recovery operation identifier.
    type: str
    required: true
  instance_id:
    description: EC2 target associated with the recovery operation.
    type: str
    required: true
  execution_id:
    description: Unique identifier of the owning execution.
    type: str
    required: true
  region:
    description: AWS region containing the recovery target.
    type: str
    required: true
  access_key:
    description: AWS access key for the approved execution identity.
    type: str
    required: true
    no_log: true
  secret_key:
    description: AWS secret key for the approved execution identity.
    type: str
    required: true
    no_log: true
  session_token:
    description: Temporary AWS session token, when applicable.
    type: str
    required: true
    no_log: true
'''

EXAMPLES = r'''
- name: Acquire exclusive execution ownership
  ire_platform.aws.recovery_execution_lock:
    action: acquire
    bucket: "{{ recovered_operation_bucket }}"
    operation_id: "{{ recovered_operation_id }}"
    instance_id: "{{ recovered_instance_id }}"
    execution_id: "{{ recovered_execution_id }}"
    region: "{{ assume_role_aws_auth.region }}"
    access_key: "{{ assume_role_aws_auth.access_key }}"
    secret_key: "{{ assume_role_aws_auth.secret_key }}"
    session_token: "{{ assume_role_aws_auth.session_token }}"
'''

RETURN = r'''
exists:
  description: Whether the execution lock exists.
  returned: always
  type: bool
key:
  description: S3 execution-lock object key.
  returned: always
  type: str
lock:
  description: Persisted execution ownership metadata.
  returned: when the lock exists
  type: dict
'''

import json
import re

from ansible.module_utils.basic import AnsibleModule


def main():
    module = AnsibleModule(
        argument_spec=dict(
            action=dict(
                type="str",
                required=True,
                choices=["read", "acquire", "verify"],
            ),
            bucket=dict(type="str", required=True),
            prefix=dict(
                type="str", default="ire/recovery-operations"
            ),
            operation_id=dict(type="str", required=True),
            instance_id=dict(type="str", required=True),
            execution_id=dict(type="str", required=True),
            region=dict(type="str", required=True),
            access_key=dict(type="str", required=True, no_log=True),
            secret_key=dict(type="str", required=True, no_log=True),
            session_token=dict(type="str", required=True, no_log=True),
        ),
        supports_check_mode=True,
    )

    p = module.params

    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", p["operation_id"]):
        module.fail_json(msg="Invalid recovery operation ID")

    if not re.fullmatch(r"i-[0-9a-fA-F]{8,17}", p["instance_id"]):
        module.fail_json(msg="Invalid recovery target instance ID")

    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", p["execution_id"]):
        module.fail_json(msg="Invalid recovery execution ID")

    if not re.fullmatch(
        r"[a-z]{2}(?:-gov)?-[a-z]+-\d+", p["region"]
    ):
        module.fail_json(msg="Invalid AWS region")

    prefix = p["prefix"].strip("/")

    if not prefix or any(
        not re.fullmatch(r"[A-Za-z0-9._-]+", part)
        or part in (".", "..")
        for part in prefix.split("/")
    ):
        module.fail_json(msg="Invalid execution-lock prefix")

    try:
        import boto3
        from botocore.exceptions import BotoCoreError, ClientError
    except ImportError:
        module.fail_json(msg="boto3 and botocore are required")

    credentials = dict(
        region_name=p["region"],
        aws_access_key_id=p["access_key"],
        aws_secret_access_key=p["secret_key"],
        aws_session_token=p["session_token"],
    )

    try:
        account_id = boto3.client(
            "sts", **credentials
        ).get_caller_identity()["Account"]

        s3 = boto3.client("s3", **credentials)
    except (BotoCoreError, ClientError):
        module.fail_json(
            msg="Unable to establish execution-lock AWS identity"
        )

    key = (
        "%s/execution-locks/%s/%s/%s.json"
        % (
            prefix,
            account_id,
            p["region"],
            p["operation_id"],
        )
    )

    lock = dict(
        schema_version=1,
        account_id=account_id,
        region=p["region"],
        operation_id=p["operation_id"],
        target_instance_id=p["instance_id"],
        execution_id=p["execution_id"],
        status="Locked",
    )

    if p["action"] in ("read", "verify"):
        try:
            result = s3.get_object(
                Bucket=p["bucket"],
                Key=key,
            )

            existing = json.loads(
                result["Body"].read().decode("utf-8")
            )

            if not isinstance(existing, dict):
                module.fail_json(
                    msg="Invalid execution-lock structure"
                )

            if (
                existing.get("account_id") != account_id
                or existing.get("region") != p["region"]
                or existing.get("operation_id") != p["operation_id"]
                or existing.get("target_instance_id") != p["instance_id"]
            ):
                module.fail_json(
                    msg="Execution-lock recovery identity mismatch"
                )

            if p["action"] == "verify":
                if (
                    existing.get("execution_id") != p["execution_id"]
                    or existing.get("status") != "Locked"
                ):
                    module.fail_json(
                        msg="Execution lock owned by another execution"
                    )

            module.exit_json(
                changed=False,
                exists=True,
                key=key,
                lock=existing,
                etag=result.get("ETag", ""),
                status=(
                    "ExecutionLockVerified"
                    if p["action"] == "verify"
                    else "ExecutionLockRead"
                ),
            )

        except ClientError as exc:
            code = exc.response.get(
                "Error", {}
            ).get("Code", "")

            if code in ("NoSuchKey", "404"):
                if p["action"] == "verify":
                    module.fail_json(
                        msg="Required execution lock does not exist"
                    )
                module.exit_json(
                    changed=False,
                    exists=False,
                    key=key,
                    status="ExecutionLockAbsent",
                )

            module.fail_json(
                msg="Unable to read execution lock",
                error_code=code,
            )

        except (ValueError, UnicodeError):
            module.fail_json(
                msg="Execution-lock record is not valid JSON"
            )

        except BotoCoreError:
            module.fail_json(msg="S3 execution-lock read failed")

    if module.check_mode:
        module.exit_json(
            changed=False,
            exists=False,
            key=key,
            status="WouldAttemptExecutionLock",
        )

    try:
        result = s3.put_object(
            Bucket=p["bucket"],
            Key=key,
            Body=json.dumps(
                lock, sort_keys=True, separators=(",", ":")
            ).encode("utf-8"),
            ContentType="application/json",
            IfNoneMatch="*",
        )

    except ClientError as exc:
        code = exc.response.get(
            "Error", {}
        ).get("Code", "")

        if code in (
            "PreconditionFailed",
            "ConditionalRequestConflict",
            "412",
            "409",
        ):
            module.fail_json(
                msg="Execution lock already exists; reconcile ownership",
                error_code=code,
                key=key,
            )

        module.fail_json(
            msg="Unable to acquire execution lock",
            error_code=code,
        )

    except BotoCoreError:
        module.fail_json(
            msg="S3 execution-lock creation failed"
        )

    module.exit_json(
        changed=True,
        exists=True,
        key=key,
        lock=lock,
        version_id=result.get("VersionId", ""),
        status="ExecutionLockAcquired",
    )


if __name__ == "__main__":
    main()
