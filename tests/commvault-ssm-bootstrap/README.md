# Commvault-Recovered Linux SSM Bootstrap PoC

## Purpose

Validate restoration of AWS Systems Manager access to an
inaccessible Linux EC2 instance without SSH, OS credentials,
or direct console access.

## Validated scenario

- Operating system: Amazon Linux 2023
- Filesystem: XFS
- SSM Agent: 3.3.5828.0
- Failure simulation: SSM Agent service deliberately disabled
- Recovery method: Offline EBS root filesystem repair
- Execution: AWS CLI and Systems Manager Run Command
- Result: Successful

## Recovery procedure

1. Confirm the original instance is inaccessible through SSM.
2. Verify the required IAM instance profile and network connectivity.
3. Stop the affected instance.
4. Create a recovery snapshot of its root EBS volume.
5. Attach the root volume to a healthy SSM-managed helper
   in the same Availability Zone.
6. Identify the disk using its EBS volume serial number.
7. Mount the recovered filesystem read-only for inspection.
8. Confirm the SSM Agent package, binary and systemd unit.
9. Unmount and remount read-write using the appropriate
   filesystem options.
10. Restore the SSM Agent service enablement.
11. Flush filesystem writes and unmount.
12. Detach the repaired volume from the helper.
13. Reattach the volume to the original instance.
14. Start the original instance.
15. Verify SSM registration, connectivity and remote execution.

## Validation evidence

- Original instance booted successfully after offline repair.
- SSM Agent became Online.
- Session Manager connection reported connected.
- AWS-RunShellScript completed successfully.
- Remote execution identity was root.
- SSM service reported enabled and active.
- Final validation marker:
  POST_RECOVERY_SSM_VALIDATION_PASSED

## Scope and limitations

This PoC validates recovery from a disabled SSM Agent on
Amazon Linux 2023 using XFS.

It does not yet validate:

- Missing or damaged SSM Agent installation
- RHEL or other Linux distributions
- Windows recovery
- Actual Commvault cross-account restoration
- End-to-end unattended AAP orchestration

The Terraform configuration is a disposable home-lab
test fixture. Its AWS identifiers and infrastructure
assumptions must not be reused in enterprise deployments.

Do not run Terraform destroy while a recovered root
volume is detached or attached to a recovery helper.

Production implementation requires approvals, explicit
volume ownership checks, KMS authorization, rollback
handling, audit logging and post-recovery validation.
