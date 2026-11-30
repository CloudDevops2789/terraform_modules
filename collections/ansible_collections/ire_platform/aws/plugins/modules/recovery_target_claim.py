#!/usr/bin/python
# -*- coding: utf-8 -*-

DOCUMENTATION = r'''
---
module: recovery_target_claim
short_description: Read or acquire exclusive recovery target ownership
description:
  - Stores a persistent EC2 recovery ownership claim in S3.
  - Uses conditional object creation to reject competing claims.
  - Never automatically deletes or replaces an existing claim.
options:
  action:
    description: Read an existing claim or attempt exclusive ownership.
    type: str
    required: true
    choices: [read, claim]
  bucket:
    description: Existing approved recovery-operation S3 bucket.
    type: str
    required: true
  prefix:
    description: S3 prefix used for recovery operation records.
    type: str
    default: ire/recovery-operations
  instance_id:
    description: EC2 instance being claimed for recovery.
    type: str
    required: true
  operation_id:
    description: Stable identifier of the recovery operation.
    type: str
    required: true
  region:
    description: AWS region containing the recovery target.
    type: str
    required: true
  access_key:
    description: Temporary AWS access key.
    type: str
    required: true
    no_log: true
  secret_key:
    description: Temporary AWS secret key.
    type: str
    required: true
    no_log: true
  session_token:
    description: Temporary AWS session token.
    type: str
    required: true
    no_log: true
'''

EXAMPLES = r'''
- name: Claim the recovered EC2
  ire_platform.aws.recovery_target_claim:
    action: claim
    bucket: "{{ recovered_operation_bucket }}"
    instance_id: "{{ recovered_instance_id }}"
    operation_id: "{{ recovered_operation_id }}"
    region: "{{ assume_role_aws_auth.region }}"
    access_key: "{{ assume_role_aws_auth.access_key }}"
    secret_key: "{{ assume_role_aws_auth.secret_key }}"
    session_token: "{{ assume_role_aws_auth.session_token }}"
'''

RETURN = r'''
exists:
  description: Whether an ownership claim exists.
  returned: always
  type: bool
key:
  description: S3 ownership claim object key.
  returned: always
  type: str
claim:
  description: Existing or newly created claim metadata.
  returned: when a claim exists
  type: dict
'''

import json
import re

from ansible.module_utils.basic import AnsibleModule


def main():
    module = AnsibleModule(
        argument_spec=dict(
            action=dict(
                type="str", required=True,
                choices=["read", "claim"]
            ),
            bucket=dict(type="str", required=True),
            prefix=dict(
                type="str", default="ire/recovery-operations"
            ),
            instance_id=dict(type="str", required=True),
            operation_id=dict(type="str", required=True),
            region=dict(type="str", required=True),
            access_key=dict(
                type="str", required=True, no_log=True
            ),
            secret_key=dict(
                type="str", required=True, no_log=True
            ),
            session_token=dict(
                type="str", required=True, no_log=True
            ),
        ),
        supports_check_mode=True,
    )

    p = module.params

    if not re.fullmatch(r"i-[0-9a-fA-F]{8,17}", p["instance_id"]):
        module.fail_json(msg="Invalid recovery target instance ID")

    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", p["operation_id"]):
        module.fail_json(msg="Invalid recovery operation ID")

    if not re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-\d+", p["region"]):
        module.fail_json(msg="Invalid AWS region")

    prefix = p["prefix"].strip("/")

    if (
        not prefix
        or any(
            not re.fullmatch(r"[A-Za-z0-9._-]+", segment)
            or segment in (".", "..")
            for segment in prefix.split("/")
        )
    ):
        module.fail_json(msg="Invalid recovery claim prefix")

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
        sts = boto3.client("sts", **credentials)
        account_id = sts.get_caller_identity()["Account"]

        s3 = boto3.client("s3", **credentials)

    except (BotoCoreError, ClientError) as exc:
        module.fail_json(
            msg="Unable to establish recovery account identity",
            error_type=type(exc).__name__,
        )

    key = (
        "%s/claims/%s/%s/%s.json"
        % (
            prefix,
            account_id,
            p["region"],
            p["instance_id"],
        )
    )

    claim = dict(
        schema_version=1,
        account_id=account_id,
        region=p["region"],
        target_instance_id=p["instance_id"],
        operation_id=p["operation_id"],
        status="Claimed",
    )

    if p["action"] == "read":
        try:
            response = s3.get_object(
                Bucket=p["bucket"], Key=key
            )
            existing = json.loads(
                response["Body"].read().decode("utf-8")
            )

            if not isinstance(existing, dict):
                module.fail_json(
                    msg="Existing claim must be a JSON object"
                )

            if (
                existing.get("target_instance_id")
                != p["instance_id"]
                or existing.get("account_id") != account_id
                or existing.get("region") != p["region"]
            ):
                module.fail_json(
                    msg="Existing target claim identity mismatch"
                )

            module.exit_json(
                changed=False,
                exists=True,
                key=key,
                claim=existing,
                etag=response.get("ETag", ""),
            )

        except ClientError as exc:
            code = exc.response.get(
                "Error", {}
            ).get("Code", "")

            if code in ("NoSuchKey", "404"):
                module.exit_json(
                    changed=False, exists=False, key=key
                )

            module.fail_json(
                msg="Unable to read recovery target claim",
                error_code=code,
            )

        except (ValueError, UnicodeError):
            module.fail_json(
                msg="Existing recovery target claim is invalid JSON"
            )

        except BotoCoreError as exc:
            module.fail_json(
                msg="S3 target claim read failed",
                error_type=type(exc).__name__,
            )

    if module.check_mode:
        module.exit_json(
            changed=False,
            exists=False,
            key=key,
            status="WouldAttemptClaim",
        )

    try:
        response = s3.put_object(
            Bucket=p["bucket"],
            Key=key,
            Body=json.dumps(
                claim, sort_keys=True, separators=(",", ":")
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
        ):
            module.fail_json(
                msg=(
                    "Recovery target already claimed or "
                    "concurrent claim conflict. Inspect S3 "
                    "before proceeding."
                ),
                error_code=code,
                key=key,
            )

        module.fail_json(
            msg="Unable to acquire recovery target claim",
            error_code=code,
        )

    except BotoCoreError as exc:
        module.fail_json(
            msg="S3 target claim creation failed",
            error_type=type(exc).__name__,
        )

    module.exit_json(
        changed=True,
        exists=True,
        key=key,
        claim=claim,
        version_id=response.get("VersionId", ""),
        status="ClaimAcquired",
    )


if __name__ == "__main__":
    main()
