#!/usr/bin/python
# -*- coding: utf-8 -*-

DOCUMENTATION = r'''
---
module: recovery_operation_update
short_description: Conditionally advance an IRE recovery operation
description:
  - Updates an existing recovery-operation record using S3 IfMatch.
  - Rejects stale ETags and unexpected recovery phases.
  - Does not modify EC2 or EBS resources.
options:
  bucket:
    description: Approved S3 recovery-operation bucket.
    type: str
    required: true
  prefix:
    description: S3 recovery-operation prefix.
    type: str
    default: ire/recovery-operations
  operation_id:
    description: Stable recovery-operation identifier.
    type: str
    required: true
  expected_etag:
    description: ETag obtained from the previous record read.
    type: str
    required: true
  expected_phase:
    description: Recovery phase expected before the update.
    type: str
    required: true
    choices: [Prepared, StopRequested, TargetStopped, RootDetached, HelperAttached]
  next_phase:
    description: Recovery phase to persist.
    type: str
    required: true
    choices: [StopRequested, TargetStopped, RootDetached, HelperAttached, RecoveryValidated]
  region:
    description: AWS region.
    type: str
    required: true
  access_key:
    description: Temporary assumed-role access key.
    type: str
    required: true
    no_log: true
  secret_key:
    description: Temporary assumed-role secret key.
    type: str
    required: true
    no_log: true
  session_token:
    description: Temporary assumed-role session token.
    type: str
    required: true
    no_log: true
'''

EXAMPLES = r'''
- name: Advance an approved operation to StopRequested
  ire_platform.aws.recovery_operation_update:
    bucket: "{{ recovered_operation_bucket }}"
    operation_id: "{{ recovered_operation_id }}"
    expected_etag: "{{ recovered_persisted_operation.etag }}"
    expected_phase: Prepared
    next_phase: StopRequested
    region: "{{ assume_role_aws_auth.region }}"
    access_key: "{{ assume_role_aws_auth.access_key }}"
    secret_key: "{{ assume_role_aws_auth.secret_key }}"
    session_token: "{{ assume_role_aws_auth.session_token }}"
'''

RETURN = r'''
etag:
  description: New ETag following a successful update.
  returned: on success
  type: str
version_id:
  description: S3 object version identifier, when available.
  returned: on success
  type: str
phase:
  description: Persisted recovery phase.
  returned: on success
  type: str
'''

import json
import re

from ansible.module_utils.basic import AnsibleModule


def main():
    module = AnsibleModule(
        argument_spec=dict(
            bucket=dict(type="str", required=True),
            prefix=dict(type="str", default="ire/recovery-operations"),
            operation_id=dict(type="str", required=True),
            expected_etag=dict(type="str", required=True),
            expected_phase=dict(
                type="str", required=True, choices=["Prepared", "StopRequested", "TargetStopped", "RootDetached", "HelperAttached"]
            ),
            next_phase=dict(
                type="str", required=True, choices=["StopRequested", "TargetStopped", "RootDetached", "HelperAttached", "RecoveryValidated"]
            ),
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

    if not prefix or any(
        not re.fullmatch(r"[A-Za-z0-9._-]+", part)
        or part in (".", "..")
        for part in prefix.split("/")
    ):
        module.fail_json(msg="Invalid S3 recovery prefix")

    # Treat ETags as opaque values returned by S3.
    # Retain their quotation marks for IfMatch comparisons.
    if not re.fullmatch(
        r'"[^"\r\n]{1,256}"', p["expected_etag"]
    ):
        module.fail_json(
            msg="Expected ETag must be a quoted S3 ETag"
        )

    allowed_transitions = {
        "Prepared": {"StopRequested"},
        "StopRequested": {"TargetStopped"},
        "TargetStopped": {"RootDetached", "HelperAttached"},
        "RootDetached": {"HelperAttached"},
        "HelperAttached": {"RecoveryValidated"},
    }

    if p["next_phase"] not in allowed_transitions.get(p["expected_phase"], set()):
        module.fail_json(msg="Invalid recovery phase transition")

    key = "%s/%s.json" % (prefix, p["operation_id"])

    try:
        import boto3
        from botocore.exceptions import BotoCoreError, ClientError
    except ImportError:
        module.fail_json(msg="boto3 and botocore are required")

    try:
        s3 = boto3.client(
            "s3",
            region_name=p["region"],
            aws_access_key_id=p["access_key"],
            aws_secret_access_key=p["secret_key"],
            aws_session_token=p["session_token"],
        )

        response = s3.get_object(
            Bucket=p["bucket"],
            Key=key,
        )

        record = json.loads(
            response["Body"].read().decode("utf-8")
        )

        if not isinstance(record, dict):
            module.fail_json(msg="Invalid recovery record structure")

        if record.get("operation_id") != p["operation_id"]:
            module.fail_json(msg="Recovery operation identity mismatch")

        if record.get("phase") != p["expected_phase"]:
            module.fail_json(
                msg="Recovery phase has changed; reconciliation required"
            )

        current_etag = response.get("ETag", "")

        if current_etag != p["expected_etag"]:
            module.fail_json(
                msg="Recovery record ETag changed; reconciliation required"
            )

        if module.check_mode:
            module.exit_json(
                changed=False,
                phase=p["next_phase"],
                status="WouldUpdate",
            )

        updated = dict(record)
        updated["phase"] = p["next_phase"]

        result = s3.put_object(
            Bucket=p["bucket"],
            Key=key,
            Body=json.dumps(
                updated, sort_keys=True, separators=(",", ":")
            ).encode("utf-8"),
            ContentType="application/json",
            IfMatch=p["expected_etag"],
        )

    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")

        if code in (
            "PreconditionFailed",
            "ConditionalRequestConflict",
            "412",
            "409",
        ):
            module.fail_json(
                msg="Conditional update conflict; reconcile before retry",
                error_code=code,
                key=key,
            )

        module.fail_json(
            msg="S3 recovery update failed",
            error_code=code,
            key=key,
        )

    except (BotoCoreError, ValueError, UnicodeError) as exc:
        module.fail_json(
            msg="Recovery update could not be verified",
            error_type=type(exc).__name__,
            key=key,
        )

    module.exit_json(
        changed=True,
        key=key,
        phase=p["next_phase"],
        status="Updated",
        etag=result.get("ETag", ""),
        version_id=result.get("VersionId", ""),
    )


if __name__ == "__main__":
    main()
