#!/usr/bin/python
# -*- coding: utf-8 -*-

DOCUMENTATION = r'''
---
module: recovery_operation_record
short_description: Read or create an IRE recovery-operation record
description:
  - Stores recovery metadata in an existing approved S3 bucket.
  - Uses conditional writes to prevent accidental overwrites.
  - Does not provision buckets or modify EC2 or EBS resources.
options:
  action:
    description: Operation to perform on the recovery record.
    type: str
    required: true
    choices: [read, create]
  bucket:
    description: Existing approved S3 bucket containing recovery records.
    type: str
    required: true
  prefix:
    description: S3 object key prefix for recovery operations.
    type: str
    default: ire/recovery-operations
  operation_id:
    description: Unique and stable recovery operation identifier.
    type: str
    required: true
  record:
    description: Recovery metadata supplied during record creation.
    type: dict
    default: {}
  region:
    description: AWS region used for the S3 API connection.
    type: str
    required: true
  access_key:
    description: Temporary AWS access key from the assumed role.
    type: str
    required: true
    no_log: true
  secret_key:
    description: Temporary AWS secret key from the assumed role.
    type: str
    required: true
    no_log: true
  session_token:
    description: Temporary AWS session token from the assumed role.
    type: str
    required: true
    no_log: true
'''

EXAMPLES = r'''
- name: Read existing recovery record
  ire_platform.aws.recovery_operation_record:
    action: read
    bucket: "{{ recovered_operation_bucket }}"
    operation_id: "{{ recovered_operation_id }}"
    region: "{{ assume_role_aws_auth.region }}"
    access_key: "{{ assume_role_aws_auth.access_key }}"
    secret_key: "{{ assume_role_aws_auth.secret_key }}"
    session_token: "{{ assume_role_aws_auth.session_token }}"
'''

RETURN = r'''
exists:
  description: Whether the recovery record exists.
  type: bool
  returned: always
record:
  description: Stored recovery operation metadata.
  type: dict
  returned: when found
key:
  description: S3 object key.
  type: str
  returned: always
'''

import json
import re

from ansible.module_utils.basic import AnsibleModule


REQUIRED_FIELDS = (
    "operation_id",
    "target_instance_id",
    "helper_instance_id",
    "root_volume_id",
    "root_device",
    "rollback_snapshot_id",
    "original_power_state",
)


def main():
    module = AnsibleModule(
        argument_spec=dict(
            action=dict(type="str", required=True, choices=["read", "create"]),
            bucket=dict(type="str", required=True),
            prefix=dict(type="str", default="ire/recovery-operations"),
            operation_id=dict(type="str", required=True),
            record=dict(type="dict", default={}),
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

    prefix = p["prefix"].strip("/")

    if not prefix or ".." in prefix.split("/"):
        module.fail_json(msg="Invalid recovery record prefix")

    key = "%s/%s.json" % (prefix, p["operation_id"])

    try:
        import boto3
        from botocore.exceptions import BotoCoreError, ClientError
    except ImportError:
        module.fail_json(msg="boto3 and botocore are required")

    client = boto3.client(
        "s3",
        region_name=p["region"],
        aws_access_key_id=p["access_key"],
        aws_secret_access_key=p["secret_key"],
        aws_session_token=p["session_token"],
    )

    if p["action"] == "read":
        try:
            response = client.get_object(Bucket=p["bucket"], Key=key)
            document = json.loads(response["Body"].read().decode("utf-8"))
            if not isinstance(document, dict):
                module.fail_json(msg="Recovery record must be a JSON object")
            if document.get("operation_id") != p["operation_id"]:
                module.fail_json(msg="Recovery record identity mismatch")
            module.exit_json(
                changed=False,
                exists=True,
                key=key,
                record=document,
                etag=response.get("ETag", ""),
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in ("NoSuchKey", "404"):
                module.exit_json(changed=False, exists=False, key=key)
            module.fail_json(
                msg="Unable to read recovery record",
                error_code=code,
            )
        except (ValueError, UnicodeError):
            module.fail_json(msg="Existing recovery record is invalid JSON")
        except BotoCoreError as exc:
            module.fail_json(msg="S3 read failed", error_type=type(exc).__name__)

    record = p["record"]

    if any(field not in record for field in REQUIRED_FIELDS):
        module.fail_json(msg="Recovery record is missing mandatory fields")

    if record["operation_id"] != p["operation_id"]:
        module.fail_json(msg="Recovery operation ID mismatch")

    if record["original_power_state"] not in ("running", "stopped"):
        module.fail_json(msg="Invalid original EC2 power state")

    if record.get("phase") != "Prepared":
        module.fail_json(msg="Initial recovery phase must be Prepared")

    if module.check_mode:
        module.exit_json(
            changed=False,
            exists=False,
            key=key,
            status="WouldCreate",
        )

    try:
        response = client.put_object(
            Bucket=p["bucket"],
            Key=key,
            Body=json.dumps(
                record, sort_keys=True, separators=(",", ":")
            ).encode("utf-8"),
            ContentType="application/json",
            IfNoneMatch="*",
        )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code in (
            "PreconditionFailed",
            "ConditionalRequestConflict",
        ):
            module.fail_json(
                msg="Recovery record already exists or a concurrent "
                    "write conflicts; inspect the existing operation",
                error_code=code,
                key=key,
            )
        module.fail_json(
            msg="Unable to create recovery record",
            error_code=code,
        )
    except BotoCoreError as exc:
        module.fail_json(
            msg="S3 creation failed",
            error_type=type(exc).__name__,
        )

    module.exit_json(
        changed=True,
        exists=True,
        key=key,
        status="Created",
        etag=response.get("ETag", ""),
        version_id=response.get("VersionId", ""),
    )


if __name__ == "__main__":
    main()
