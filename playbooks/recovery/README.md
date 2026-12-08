# Linux Offline SSM Recovery

## 1. Purpose

Restore AWS Systems Manager (SSM) management access to a recovered Linux
EC2 instance whose SSM Agent is missing or nonfunctional.

The automation temporarily transfers the root EBS volume and explicitly
approved additional system EBS volumes to a dedicated recovery helper.

After offline remediation, the volumes are returned to the original
instance with their original device mappings and DeleteOnTermination
settings.

Backup restoration is a prerequisite and is not performed by this
automation.

## 2. Recovery Architecture

```mermaid
flowchart TD
    A[Recovered Linux EC2] --> B[JT 01 - Prepare Recovery]
    B --> C[Discover approved recovery volumes]
    C --> D[Create rollback snapshots]
    D --> E[Attach volumes to helper]
    E --> F[JT 02 - Offline Remediation]
    F --> G[Discover storage and filesystems]
    G --> H[Verify and install SSM Agent]
    H --> I[Configure service and sudoers]
    I --> J[Unmount and deactivate recovery LVM]
    J --> K[JT 03 - Restore and Validate]
    K --> L[Restore original EBS settings]
    L --> M[Associate IAM profile and start EC2]
    M --> N[Validate EC2 health and SSM]
    N --> O[Recovery successful]
```

The Linux offline recovery architecture consists of exactly three job templates.

| Stage | Playbook | Responsibility |
| --- | --- | --- |
| JT 01 | prepare_linux_ssm_recovery.yml | Discover, snapshot and transfer recovery volumes |
| JT 02 | remediate_linux_ssm_recovery.yml | Perform offline SSM remediation |
| JT 03 | restore_linux_ssm_recovery.yml | Restore volumes, start EC2 and validate SSM |

All playbooks are located under `playbooks/recovery/`.

The implementation does not require a separate S3 state machine,
custom execution lock or additional orchestration service.

## 3. Authentication

All three recovery playbooks invoke the existing
`ire_platform.aws.assume_role` role.

The controller AWS credential supplies bootstrap credentials for STS.

The AssumeRole implementation validates the expected AWS account and
publishes temporary AWS credentials through `assume_role_aws_auth`.

The published credentials are consumed by AWS Ansible modules and
Boto3 operations.

Do not replace this mechanism with static AWS credentials or omit
the temporary session token.

The controller credential, assumed AWS role, helper instance profile
and recovered target instance profile are distinct components.

## 4. Prerequisites

- Authorized EBS-backed Linux EC2 target.
- Dedicated SSM-managed Linux recovery helper.
- Target and helper in the same expected VPC and Availability Zone.
- Compatible target and helper processor architecture.
- Sufficient helper EBS attachment capacity and disk space.
- Approved helper and target IAM instance profiles.
- Required AWS API permissions through the existing AssumeRole role.
- Approved KMS permissions for encrypted EBS volumes.
- Compatible Ansible, amazon.aws, Boto3 and botocore versions.
- Helper access to required package repositories and SSM distribution
  endpoints.
- Target connectivity to regional Systems Manager endpoints.
- Approved signing key bundled with the recovery role.
- Authorization to modify and start the recovered workload.

Amazon Linux 2023 x86_64 is the validated recovery helper platform.

The collection dependency baseline includes:

| Collection | Version |
| --- | --- |
| amazon.aws | 10.3.2 |
| awx.awx | 23.6.0 |

Reconcile collection and Python dependency versions with the approved
controller execution environment.

No inbound SSH access is required by this automation.

Restrict `iam:PassRole` to approved target instance roles.

Chroot is not a security isolation boundary. Recovered operating
system binaries and RPM scriptlets may execute with helper privileges.

Potentially compromised workloads must be processed only under an
approved isolated recovery architecture and security policy.

## 5. Storage Architecture

```mermaid
flowchart TD
    A[Recovered EC2] --> B[Root EBS]
    A --> C[Additional system EBS]
    A --> D[Independent application EBS]
    B --> E[Recovery helper]
    C --> E
    E --> F[Offline SSM remediation]
    F --> G[Return recovery volumes]
    G --> A
    D --> H[Remains attached to target]
```

The root EBS volume is discovered dynamically using the EC2 root
device mapping.

Additional system EBS volumes must be explicitly identified and
approved by the recovery operator.

The automation does not infer storage scope from EBS attachment
order or Linux NVMe device names.

Independent application EBS volumes remain attached to the original
target and are excluded from remediation.

### Qualified storage configurations

- Standard partition-based XFS root filesystem.
- LVM-based XFS root filesystem.
- Separate operating system EBS volumes.
- Multiple recovery volume groups.
- Volume groups spanning multiple physical volumes.
- Separate and nested system filesystems.
- Already-active recovery logical volumes with zero open references.
- Independent application volume groups on excluded EBS volumes.
- Mixed original DeleteOnTermination settings.

Required system filesystems are discovered from the recovered
operating system configuration.

Incomplete volume groups, ambiguous storage identities, unsupported
storage layouts and unsafe active device mappings must not be
remediated.

Automatic classification of additional system and application EBS
volumes is not implemented.

## 6. Recovery Launch Variables

| Variable | Scope | Requirement |
| --- | --- | --- |
| assume_role_role_arn | All JTs | Approved AWS IAM role ARN |
| assume_role_aws_region | All JTs | Recovery region |
| assume_role_expected_account_id | All JTs | Expected account ID as string |
| recovered_expected_vpc_id | All JTs | Expected VPC ID |
| recovered_instance_id | All JTs | Required target EC2 ID |
| recovered_helper_instance_id | All JTs | Required helper EC2 ID |
| recovered_system_volume_ids | JT 01 | Optional list; default empty |
| recovered_allow_detached_signature_install | JT 02 | Optional Boolean; default false |
| recovered_instance_profile_name | JT 03 | Required target instance profile |

Use the same target and helper IDs throughout all three stages.

Account, region, VPC and AssumeRole values must be supplied through
approved environment-specific controller configuration.

### JT 01 - Root-only recovery

```yaml
recovered_instance_id: i-REPLACE_TARGET
recovered_helper_instance_id: i-REPLACE_HELPER
recovered_system_volume_ids: []
```

### JT 01 - Multi-volume recovery

```yaml
recovered_instance_id: i-REPLACE_TARGET
recovered_helper_instance_id: i-REPLACE_HELPER
recovered_system_volume_ids:
  - vol-REPLACE_SYSTEM_VOLUME_1
  - vol-REPLACE_SYSTEM_VOLUME_2
```

Do not include the root EBS volume in the additional system volume
list because the root is discovered automatically.

Do not include independent application volumes.

### JT 02 - Standard remediation

```yaml
recovered_instance_id: i-REPLACE_TARGET
recovered_helper_instance_id: i-REPLACE_HELPER
recovered_allow_detached_signature_install: false
```

### JT 02 - Approved RHEL 10 compatibility exception

```yaml
recovered_instance_id: i-REPLACE_TARGET
recovered_helper_instance_id: i-REPLACE_HELPER
recovered_allow_detached_signature_install: true
```

The compatibility exception must not be enabled without explicit
security approval.

### JT 03 - Restore and validate

```yaml
recovered_instance_id: i-REPLACE_TARGET
recovered_helper_instance_id: i-REPLACE_HELPER
recovered_instance_profile_name: approved-recovery-instance-profile
```

The target instance profile name must reference an approved existing
IAM instance profile.

## 7. JT 01 - Prepare Recovery

JT 01 performs the following operations:

1. Authenticate using the existing AssumeRole implementation.
2. Discover the recovered instance and helper.
3. Validate recovery resource scope.
4. Discover the original root EBS attachment.
5. Include explicitly approved additional system volumes.
6. Stop the target when required.
7. Create a rollback snapshot for each selected volume.
8. Wait for snapshot completion.
9. Preserve original attachment metadata.
10. Detach approved recovery volumes.
11. Attach the volumes to the helper.
12. Record successful preparation metadata.

Already-stopped targets are supported.

The automation preserves the original attachment device name and
DeleteOnTermination setting for every transferred volume.

DeleteOnTermination is disabled while recovery volumes are attached
to the helper.

Independent application EBS volumes remain attached to the target.

## 8. JT 02 - Offline Remediation

JT 02 performs the following operations:

1. Authenticate using the existing AssumeRole implementation.
2. Discover prepared recovery volumes from EBS metadata.
3. Validate recovery scope and helper attachment state.
4. Prepare required helper dependencies.
5. Identify recovery disks by EBS-backed device serial.
6. Discover partitions, physical volumes and volume groups.
7. Validate logical volume activation state.
8. Discover the recovered root filesystem.
9. Mount required operating system filesystems.
10. Download and verify the SSM Agent package.
11. Install or repair the SSM Agent.
12. Enable the SSM Agent service.
13. Configure and validate sudoers.
14. Unmount recovery filesystems.
15. Deactivate recovery logical volumes.
16. Record successful remediation metadata.

### LVM activation handling

Already-active recovery logical volumes are permitted when their
identity is verified and their device-mapper open count is zero.

Logical volumes with unsafe open references must not be remediated.

The automation must not deactivate unrelated helper or application
volume groups.

### Nested filesystems

Required system filesystems are mounted in dependency order.

Examples include:

- /var
- /var/log
- /var/log/audit
- /var/tmp
- /opt
- /tmp

Additional filesystem dependencies must be available within the
approved recovery volume scope.

Missing required filesystems cause remediation to fail rather than
installing software into an incorrect underlying directory.

## 9. Package Verification and RHEL 10 Compatibility

The automation downloads the SSM Agent RPM and its detached
signature.

The detached signature is verified using the approved AWS signing
key bundled with the recovery role.

The standard RPM installation path remains the default.

### RHEL 10 signing certificate compatibility

Some RHEL 10 environments reject the AWS RPM signing certificate
because its certificate binding uses SHA-1.

This can occur even when the package signature uses a stronger
digest.

A transaction-local compatibility exception is available through:

```yaml
recovered_allow_detached_signature_install: true
```

The exception is permitted only when:

- Explicit operator and security approval has been obtained.
- Detached signature verification succeeds.
- The signing fingerprint matches the approved AWS signing key.
- The detached signature uses an accepted strong digest.
- RPM key import fails with the recognized compatibility condition.

The exception bypasses the RPM transaction signature check only
after successful independent signature verification.

The system-wide cryptographic policy is not modified.

Keep this exception disabled by default.

Do not use it to bypass invalid or unverified package signatures.

## 10. JT 03 - Restore and Validate

JT 03 performs the following operations:

1. Authenticate using the existing AssumeRole implementation.
2. Validate successful JT 02 remediation metadata.
3. Verify recovery snapshot availability.
4. Confirm helper filesystem and device-mapper cleanup.
5. Detach recovery volumes from the helper.
6. Restore each volume to its original EC2 device mapping.
7. Restore original DeleteOnTermination settings.
8. Associate the approved target IAM instance profile.
9. Start the recovered target instance.
10. Confirm IAM instance profile association.
11. Validate EC2 health checks.
12. Wait for SSM registration.
13. Execute functional SSM Run Command validation.
14. Record successful restoration metadata.

The target is started even if its original power state was stopped.

An existing conflicting target IAM instance profile must not be
silently replaced.

EC2 health checks alone do not establish successful SSM recovery.

Successful recovery also requires functional SSM command execution.

## 11. Controller Configuration as Code

Recovery job templates must be managed through the existing
centralized controller Configuration as Code framework.

Do not introduce a separate recovery-specific controller
provisioning playbook.

The centralized organizational configuration must define exactly
three Linux offline recovery job templates.

| Job template | Playbook |
| --- | --- |
| F:IRE Linux Recovery 01 - Prepare Recovery | playbooks/recovery/prepare_linux_ssm_recovery.yml |
| F:IRE Linux Recovery 02 - Offline Remediation | playbooks/recovery/remediate_linux_ssm_recovery.yml |
| F:IRE Linux Recovery 03 - Restore and Validate | playbooks/recovery/restore_linux_ssm_recovery.yml |

Each job template must reference the existing approved:

- Controller organization.
- Source control project.
- Execution environment.
- Inventory.
- AWS bootstrap credential.

Required launch settings:

| Setting | Value |
| --- | --- |
| ask_variables_on_launch | true |
| allow_simultaneous | false |

Recovery-specific variables are supplied as YAML extra variables
during job launch.

A separate survey is not required.

The centralized template definitions must follow the existing
repository schema and controller configuration conventions.

Synchronize the controller project with the approved implementation
revision before executing recovery jobs.

Restrict job execution and launch variable changes to authorized
recovery operators.

Environment identity and recovery inputs must be validated by the
implementation and operational procedure.

Disabling simultaneous execution on an individual template is not
a cross-template or cross-workflow execution lock.

Serialize recovery operations on each target and helper.

Do not execute multiple unfinished recovery operations against the
same helper.

A helper may be reused sequentially after verifying complete cleanup
and confirming that no previous recovery volumes remain attached.

## 12. Recovery Metadata

The automation records recovery metadata using EBS tags.

| Tag | Purpose |
| --- | --- |
| IRERecoveryTarget | Original target instance |
| IRERecoveryHelper | Recovery helper instance |
| IREOriginalRootDevice | Original attachment device for each volume |
| IREOriginalDeleteOnTermination | Original termination behavior |
| IREOriginalPowerState | Original target power state |
| IRERollbackSnapshot | Pre-remediation volume snapshot |
| IRERecoveryPhase | Recovery lifecycle state |

Despite its historical name, IREOriginalRootDevice records the
original attachment device for each transferred recovery volume.

### Recovery lifecycle

```mermaid
flowchart LR
    A[preparing] --> B[prepared]
    B --> C[remediated]
    C --> D[restored]
```

| Phase | Meaning |
| --- | --- |
| preparing | Preparation is in progress |
| prepared | Recovery volume is ready for remediation |
| remediated | Offline remediation has succeeded |
| restored | Restoration and SSM validation have succeeded |

JT 03 requires successful remediation metadata.

Preserve recovery metadata and rollback snapshots until recovery
acceptance.

## 13. SSM Administrative Access

The remediation role configures sudoers access for `ssm-user`.

Current SSM Agent versions may create the account only when the
first interactive Session Manager session is established.

Do not interpret a missing `ssm-user` account before the first
interactive session as an SSM installation failure.

The automation does not need to manually create the account.

Validate interactive access using:

```bash
whoami
id
sudo -n id
sudo -n visudo -c
systemctl is-active amazon-ssm-agent
```

The configured passwordless sudo policy requires explicit enterprise
security approval.

Session Manager preferences and Run As configurations must remain
aligned with the approved administrative access model.

## 14. Operational Runbook

1. Confirm backup restoration and recovery authorization.
2. Identify the approved target and helper.
3. Verify account, region, VPC, AZ and KMS requirements.
4. Confirm helper SSM connectivity and attachment capacity.
5. Record original EBS mappings and application integrity evidence.
6. Identify all operating system storage dependencies.
7. Launch JT 01 with approved system volume IDs.
8. Verify snapshot completion and recovery volume transfer.
9. Launch JT 02 using the same target and helper IDs.
10. Confirm signature verification and agent installation.
11. Confirm filesystem cleanup and LVM deactivation.
12. Launch JT 03 with the approved target IAM instance profile.
13. Verify restored EBS mappings and DeleteOnTermination settings.
14. Confirm healthy EC2 status and functional SSM Run Command.
15. Validate expected filesystems and application integrity.
16. Establish an interactive Session Manager session.
17. Verify approved administrative access.
18. Retain rollback snapshots until recovery acceptance.

## 15. Failure Handling

Stop the recovery sequence when any job fails.

Review controller output, SSM command output, recovery metadata,
EBS attachments, snapshot status and helper filesystem state.

Never force detach mounted filesystems or active storage mappings.

Do not manually deactivate unrelated volume groups.

Determine the actual recovery state before retrying any job.

### SSM registration timeout

JT 03 waits for the recovered instance to register with Systems Manager.

The current registration wait performs 90 polling attempts with
a 10-second interval.

Actual elapsed time also includes AWS API execution overhead.

If registration times out, best-effort AWS-side diagnostics report:

- EC2 instance configuration and health.
- IAM instance profile associations.
- Requested IAM profile and associated roles.
- Instance metadata configuration.
- SSM managed-node registration information.
- VPC DNS attributes.
- Regional SSM VPC endpoint inventory.
- Target and endpoint security groups.
- Target subnet route table.
- Target subnet network ACL.

```mermaid
flowchart TD
    A[EC2 health validated] --> B[Wait for SSM registration]
    B --> C{SSM Online}
    C -->|Yes| D[Functional SSM validation]
    C -->|Timeout| E[Collect AWS diagnostics]
    E --> F[EC2 and IAM information]
    E --> G[Metadata and SSM information]
    E --> H[Network and endpoint information]
    F --> I[Report diagnostic evidence]
    G --> I
    H --> I
    I --> J[Preserve original failure]
```

Diagnostic API failures are reported independently.

The original registration timeout is preserved.

The diagnostic collector performs read-only AWS operations.

It does not change IAM policies, instance metadata settings, security
groups, routing, network ACLs or firewall configuration.

Additional diagnostic API read permissions may be required.

AWS-side inventory does not establish effective IAM authorization
or guest-level network connectivity.

Centralized VPC endpoints may not appear in the target VPC inventory.

Automatic EC2 console output collection is excluded to avoid
unnecessary exposure of potentially sensitive boot information.

Where alternate approved guest access is available, investigate:

```bash
ssm-cli get-diagnostics --output table

systemctl status amazon-ssm-agent --no-pager

journalctl -u amazon-ssm-agent -n 100 --no-pager

tail -100 /var/log/amazon/ssm/amazon-ssm-agent.log
```

Investigate DNS resolution, HTTPS connectivity, endpoint policies,
IMDS credential access, guest networking, Transit Gateway routing
and inspection firewall policies as applicable.

## 16. Rollback

Each approved recovery volume receives a rollback snapshot before
offline modification.

Snapshots represent the pre-remediation disk state and do not
necessarily contain a working SSM configuration.

Individual volume snapshots do not constitute an application-aware
or atomic multi-volume backup.

Rollback is not automatically executed by the recovery templates.

Use the approved EBS snapshot restoration procedure when rollback
is required.

Preserve the original attachment mappings and termination settings
during rollback.

Independent application volumes are outside the remediation
snapshot scope.

Retain rollback snapshots until recovery acceptance and approved
retention requirements have been satisfied.

## 17. Functional Validation

The compatibility-enhanced core implementation was validated against
the following Linux recovery configurations.

| Validation | RHEL 9.8 | RHEL 10.3 |
| --- | --- | --- |
| Processor architecture | x86_64 | x86_64 |
| Root filesystem | LVM XFS | Standard XFS |
| Recovery EBS volumes | 2 | 3 |
| Recovery VGs | 2 | 1 |
| Multi-PV system VG | Not exercised | Passed |
| Already-active recovery LVs | Passed | Not exercised |
| Nested system filesystems | Passed | Passed |
| Standard RPM installation | Passed | Certificate rejected |
| Verified signature exception | Not required | Passed |
| JT 01 preparation | Passed | Passed |
| JT 02 remediation | Passed | Passed |
| JT 03 restoration | Passed | Passed |
| Original attachment mappings | Passed | Passed |
| DeleteOnTermination preservation | Passed | Passed |
| Missing target IAM profile recovery | Passed | Passed |
| SSM Agent reinstallation | Passed | Passed |
| SSM registration | Passed | Passed |
| Functional SSM Run Command | Passed | Passed |
| Interactive Session Manager | Passed | Passed |
| Administrative sudo | Passed | Passed |
| Application data checksum | Passed | Passed |
| SELinux enforcing | Passed | Passed |
| Default cryptographic policy | Preserved | Preserved |
| Filesystem mount validation | Passed | Passed |
| Failed systemd services | None | None |
| Fstab validation | Passed | Passed |
| Helper cleanup | Passed | Passed |

Functional testing also demonstrated sequential recovery helper reuse.

Both compatibility scenarios completed without manual offline
remediation.

The core implementation was qualified at commit `9925ef5`.

The subsequent SSM registration diagnostic enhancement passed six
mocked control-flow and failure-isolation tests:

- Successful registration path.
- Registration timeout.
- Diagnostic API access denial.
- Missing local VPC endpoints.
- Unexpected diagnostic collector failure.
- Unrelated runtime error.

Live AWS execution of the diagnostic timeout path remains to be
qualified.

All three recovery playbooks passed Ansible syntax validation.
Python and Bash source files passed static syntax checks.

Observed recovery execution times are not production RTO guarantees.

## 18. Limitations

The following remain outside the validated scope or require
separate qualification:

- Automatic system and application volume classification.
- Individual logical volumes spanning multiple physical volumes.
- Duplicate or conflicting volume group identities.
- LUKS, software RAID, thin pools and advanced storage layouts.
- Other Linux distributions and processor architectures.
- Actual backup-product restored workload qualification.
- Cross-account customer-managed KMS dependencies.
- Restricted enterprise network paths.
- Comprehensive negative-path and concurrent execution testing.
- Application-level and database-level recovery consistency.
- Production security and operational acceptance.

Synthetic application checksum validation does not establish
database-level recoverability.

Successful recovery testing does not establish universal Linux
storage compatibility or production readiness.

## 19. References

- [AWS Systems Manager](https://docs.aws.amazon.com/systems-manager/)
- [AWS Session Manager](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager.html)
- [AWX Job Templates](https://docs.ansible.com/projects/awx/en/24.6.1/userguide/job_templates.html)
- [Ansible awx.awx.job_template](https://docs.ansible.com/projects/ansible/latest/collections/awx/awx/job_template_module.html)

## 20. SSM Bootstrap for Existing Agents

This recovery pattern applies to Windows and Linux EC2 workloads
with an existing functional SSM Agent.

It does not require offline EBS remediation.

```mermaid
flowchart TD
    A[Recovered EC2] --> B[Validate target and IAM profile]
    B --> C[Associate approved instance profile]
    C --> D[Ensure EC2 is running]
    D --> E[Validate EC2 health]
    E --> F[Wait for SSM registration]
    F --> G{Operating system}
    G -->|Windows| H[PowerShell validation]
    G -->|Linux| I[Shell validation]
    H --> J[SSM bootstrap successful]
    I --> J
```

### Playbook and role

- Playbook: `playbooks/recovery/bootstrap_ssm.yml`
- Role: `ire_platform.aws.ssm_bootstrap`
- Job template: `F:IRE SSM Bootstrap - Existing Agent`

The role reuses the existing mandatory AssumeRole implementation.

### Launch variables

```yaml
recovered_instance_id: i-REPLACE_TARGET
recovered_expected_vpc_id: vpc-REPLACE_VPC
recovered_instance_profile_name: approved-recovery-instance-profile
```

Environment identity and AssumeRole variables must be supplied
through the existing approved controller configuration.

### Optional variables

| Variable | Default |
| --- | --- |
| ssm_bootstrap_registration_timeout | 900 seconds |
| ssm_bootstrap_poll_interval | 10 seconds |

### Prerequisites

- Existing functional SSM Agent installed and running.
- Approved EC2 instance profile with required SSM permissions.
- Access to instance metadata credentials.
- Connectivity to required regional Systems Manager endpoints.
- Authorization to start the recovered instance if stopped.
- Required EC2, IAM and SSM permissions through AssumeRole.

### Behavior

The role associates the requested instance profile if none exists.

An existing correct profile is retained.

Conflicting profiles are not automatically replaced.

Stopped instances are started. Running instances are not restarted.

The role waits for SSM registration and discovers the operating system
through Systems Manager.

Windows validation uses AWS-RunPowerShellScript.

Linux validation uses AWS-RunShellScript and expects a systemd-managed
amazon-ssm-agent service.

Successful execution publishes SSM_BOOTSTRAP_SUCCESS.

No EBS volumes are detached or modified. No rollback snapshots or
recovery helper are required. The agent is not installed or repaired.

The existence of an ssm-user account is not required for registration.

Run Command validation does not establish interactive administrative
access. Session Manager access must be validated separately where needed.

### Controller integration

Add one bootstrap job template through the existing centralized
controller Configuration as Code framework.

Retain the three existing Linux offline recovery templates.

The bootstrap job template must use the approved project, execution
environment, inventory and AWS bootstrap credential.

Set ask_variables_on_launch to true and allow_simultaneous to false.

### Recovery pattern selection

| Scenario | Recovery pattern |
| --- | --- |
| Windows with functional SSM Agent | Existing-agent bootstrap |
| Linux with functional SSM Agent | Existing-agent bootstrap |
| Linux without functional SSM Agent | Linux offline recovery |
| Windows without functional SSM Agent | Future Windows offline recovery |

### Qualification status

The existing-agent bootstrap implementation requires functional
qualification against approved Windows and Linux test workloads.

The previously qualified Linux offline recovery implementation
remains unchanged.
