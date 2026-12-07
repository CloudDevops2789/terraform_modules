# Linux offline SSM recovery

## Purpose
Restore AWS Systems Manager (SSM) management access to a recovered Linux EC2 instance whose SSM Agent is missing or nonfunctional. The automation operates on the existing root EBS volume using an approved recovery helper and returns it to the original instance. Backup restoration is a prerequisite, not part of this automation.

## Execution sequence

```mermaid
flowchart TD
    A[Recovered EC2] --> B[JT 01 - Prepare]
    B --> C[Snapshot and attach root EBS to helper]
    C --> D[JT 02 - Offline remediation]
    D --> E[Discover filesystems, repair agent and sudoers]
    E --> F[Unmount and deactivate recovery LVM]
    F --> G[JT 03 - Restore and validate]
    G --> H[Reattach root, associate IAM profile, start EC2]
    H --> I[Validate EC2 and SSM]
```

| Job template | Playbook under `playbooks/recovery/` | Responsibility |
| --- | --- | --- |
| IRE-SSM-01-Prepare-Recovery | `prepare_linux_ssm_recovery.yml` | Discover root mapping, stop if necessary, create completed rollback snapshot, retain metadata and attach root volume to helper. |
| IRE-SSM-02-Offline-Remediation | `remediate_linux_ssm_recovery.yml` | Identify EBS by serial, detect root and required system filesystems, verify signed agent RPM, install or repair agent, enable service, repair sudoers and clean up. |
| IRE-SSM-03-Restore-and-Validate | `restore_linux_ssm_recovery.yml` | Check cleanup, return root EBS using original device and DeleteOnTermination, associate requested profile, start EC2 and validate SSM. |

## Authentication and prerequisites

All three playbooks invoke `ire_platform.aws.assume_role`. The controller AWS credential supplies bootstrap credentials for STS; the role validates the expected account and publishes temporary credentials in `assume_role_aws_auth` for AWS modules and Boto3 operations. Do not replace these with static keys or omit the session token. Confirm the deployed role exposes the same contract.

- Approved recovered EBS-backed Linux EC2 and dedicated SSM-managed Linux helper, in the same availability zone and expected VPC. The helper needs sufficient attachment slots, disk space and tooling; Amazon Linux 2023 x86_64 is the validated helper platform.
- Helper and target instance profiles with required Systems Manager permissions; the target profile is supplied to JT 03. Controller credential and EC2 profiles are distinct.
- Scoped assumed-role access to EC2 discovery, stop/start, EBS attach/detach and tagging, snapshot creation/discovery, instance attribute changes, IAM profile association/discovery and SSM command submission/status. Restrict `iam:PassRole` to the approved target instance role. Validate KMS key permissions and grants where applicable.
- Execution environment with Ansible, `amazon.aws` and compatible Boto3/botocore. Validated collection baseline: `amazon.aws` 10.3.2; controller CaC uses `awx.awx` 23.6.0. Reconcile with approved execution environment versions.
- Helper connectivity to Systems Manager, package repositories and approved SSM RPM/signature distribution endpoints. Retain and verify the approved signing key bundled with the role. No inbound SSH is required for this workflow.
- Authorization to modify the recovered workload and start it after remediation. Use approved network isolation and security review before mounting recovered disks. Chroot is not a security boundary; potentially compromised binaries may execute with helper privileges. Do not process untrusted workloads without an approved isolation design.

## Controller configuration as code

Use `controller/recovery/configure_job_templates.yml` with a populated copy of `controller/recovery/vars.example.yml`. Existing controller organization, project, localhost inventory, AWS credential and execution environment must already exist. Synchronize the project with the approved recovery implementation before provisioning templates.

```bash
ansible-galaxy collection install awx.awx:23.6.0
cp controller/recovery/vars.example.yml /secure/path/recovery-vars.yml
# Populate the copied file with approved environment values.
# Supply CONTROLLER_HOST and CONTROLLER_OAUTH_TOKEN through approved secret handling.
ansible-playbook -i localhost, controller/recovery/configure_job_templates.yml \
  -e @/secure/path/recovery-vars.yml
```

The CaC creates or updates only the three named templates. It does not launch recovery jobs. The provisioning token must have permission to manage these templates and associate existing controller objects. TLS verification remains enabled; configure trusted CA certificates if required. The recovery execution environment and the environment running CaC may differ.

### Recovery variables

| Variable | Scope | Purpose |
| --- | --- | --- |
| `assume_role_role_arn` | All | Approved AWS IAM role ARN |
| `assume_role_aws_region` | All | Recovery region |
| `assume_role_expected_account_id` | All | Expected account ID as a string |
| `recovered_expected_vpc_id` | All | Expected VPC |
| `recovered_instance_id` | All, required survey | Recovered EC2 instance ID |
| `recovered_helper_instance_id` | All, required survey | Recovery helper EC2 instance ID |
| `recovered_instance_profile_name` | JT 03 | Approved target instance profile name |

Supply the identical target/helper pair at every stage. Environment identity parameters are fixed by CaC; arbitrary extra variables are not prompted. Survey inputs are required, but their format and resource ownership must be verified by the recovery implementation and operator. Restrict template execution to authorized operators. Disabling simultaneous execution is not a cross-template lock; serialize operations on a shared helper and target.

## Operator runbook

1. Confirm backup restoration, authorized target/helper IDs, account, region, VPC, AZ, KMS access and helper SSM health. Record original volume mappings, application data checksums and power state.
2. Launch JT 01. Confirm success, completed rollback snapshot, original root-device and DeleteOnTermination metadata, root EBS attached to helper and secondary volumes unchanged.
3. Launch JT 02 with the same IDs. Confirm signature verification, correct root/system mounts, agent installation, sudoers validation, successful unmount and LVM deactivation. Do not proceed if any recovered filesystem or device-mapper mapping remains active.
4. Launch JT 03 with the same IDs. Confirm original root mapping, DeleteOnTermination, associated instance profile, running state, healthy EC2 and successful SSM Run Command. JT 03 starts the target even if it was originally stopped.
5. Independently validate mount points, filesystem UUIDs, application checksums, SELinux policy state and failed services. Establish an interactive Session Manager session and verify the approved user can perform authorized sudo operations. `ssm-user` may be provisioned on first session. The current role configures passwordless sudo for that user; obtain explicit security approval for this policy.

## Failure handling and rollback

Stop the sequence on failure. Review controller and SSM command output and inspect current EC2/EBS state before retrying. Do not force detach mounted or active volumes. Preserve recovery tags and rollback snapshot until acceptance. The snapshot represents the pre-remediation root disk, not necessarily a working SSM state. If rollback is required, use the approved EBS snapshot restoration procedure in the correct AZ, with original root mapping and termination behavior. Rollback is not automatically executed by these templates. Secondary data volumes are not included in the root snapshot.

## Validation scope and limitations

Functional validation covers RHEL 9.8 x86_64 with standard XFS partitions and a separate LVM scenario containing root, var, var/log, opt and home LVs plus an independent application VG on secondary EBS. The LVM scenario demonstrated missing-agent remediation, disabled sudoers inclusion repair, missing profile association, already-stopped target handling, clean LVM deactivation, preserved application attachment and matching synthetic data checksum, successful interactive session and passwordless sudo with SELinux enforcing. All three jobs completed successfully; combined execution time was approximately eight minutes, excluding queue time and backup restoration. This is not an RTO guarantee.

Supported layouts must be verified before use: the current implementation expects a discoverable root filesystem and, for LVM, one recovery VG on the root EBS with supported ordinary LVs. Multi-PV VGs spanning volumes, duplicate VG identities, LUKS, RAID, thin pools, other distributions and architectures are not established by this validation. Separate application volumes remain attached to the target and are not remediated. Synthetic checksum testing is not database-level recovery validation. Actual backup-product restored workloads, cross-account customer-managed KMS keys, restricted network paths and enterprise security acceptance require additional validation. Do not declare production readiness solely from these tests.

## References

- [Controller job templates](https://docs.ansible.com/projects/awx/en/24.6.1/userguide/job_templates.html)
- [awx.awx.job_template](https://docs.ansible.com/projects/ansible/latest/collections/awx/awx/job_template_module.html)
