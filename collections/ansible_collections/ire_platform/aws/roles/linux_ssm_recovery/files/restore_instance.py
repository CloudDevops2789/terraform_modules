import boto3
import json
import sys
import time

config = json.load(sys.stdin)

target = config["target"]
helper = config["helper"]
profile = config["profile"]
expected_vpc = config["vpc"]

ec2 = boto3.client("ec2")
ssm = boto3.client("ssm")
iam = boto3.client("iam")


def log(message):
    print(message, flush=True)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def instance(instance_id):
    return ec2.describe_instances(
        InstanceIds=[instance_id]
    )["Reservations"][0]["Instances"][0]


def wait_until(description, check, attempts=60, delay=10):
    log(description)
    for _ in range(attempts):
        result = check()
        if result:
            return result
        time.sleep(delay)
    raise RuntimeError("Timeout: " + description)


def run_ssm(instance_id, commands):
    command_id = ssm.send_command(
        InstanceIds=[instance_id],
        DocumentName="AWS-RunShellScript",
        Parameters={
            "commands": commands,
            "executionTimeout": ["120"]
        }
    )["Command"]["CommandId"]

    log("SSM command ID: " + command_id)

    def completed():
        try:
            result = ssm.get_command_invocation(
                CommandId=command_id,
                InstanceId=instance_id
            )
        except ssm.exceptions.InvocationDoesNotExist:
            return None

        if result["Status"] in [
            "Pending", "InProgress", "Delayed", "Cancelling"
        ]:
            return None

        log(result.get("StandardOutputContent", ""))
        log(result.get("StandardErrorContent", ""))

        require(
            result["Status"] == "Success"
            and result["ResponseCode"] == 0,
            "SSM command failed: " + result["Status"]
        )

        return result

    return wait_until(
        "Waiting for SSM command",
        completed,
        attempts=36,
        delay=5
    )


log("===== VALIDATE RECOVERY RESOURCES =====")

require(target != helper, "Target and helper must differ")

target_info = instance(target)
helper_info = instance(helper)

require(
    target_info["VpcId"] == expected_vpc
    and helper_info["VpcId"] == expected_vpc,
    "Unexpected VPC"
)

volumes = ec2.describe_volumes(
    Filters=[
        {
            "Name": "tag:IRERecoveryTarget",
            "Values": [target]
        },
        {
            "Name": "tag:IRERecoveryHelper",
            "Values": [helper]
        }
    ]
)["Volumes"]

require(len(volumes) == 1, "Expected exactly one recovery volume")

volume = volumes[0]
volume_id = volume["VolumeId"]

tags = {
    tag["Key"]: tag["Value"]
    for tag in volume.get("Tags", [])
}

root_device = tags["IREOriginalRootDevice"]
delete_value = tags["IREOriginalDeleteOnTermination"]

require(
    delete_value.lower() in ["true", "false"],
    "Invalid original DeleteOnTermination value"
)

delete_on_termination = delete_value.lower() == "true"

require(
    target_info["RootDeviceName"] == root_device,
    "Original root-device mapping mismatch"
)

require(
    volume["AvailabilityZone"]
    == target_info["Placement"]["AvailabilityZone"],
    "Recovery volume and target AZ mismatch"
)

require(
    not volume.get("MultiAttachEnabled", False),
    "Multi-attach volume is unsupported"
)

snapshot_id = tags["IRERollbackSnapshot"]

snapshot = ec2.describe_snapshots(
    SnapshotIds=[snapshot_id]
)["Snapshots"][0]

require(
    snapshot["State"] == "completed"
    and snapshot["VolumeId"] == volume_id,
    "Rollback snapshot validation failed"
)

profile_arn = iam.get_instance_profile(
    InstanceProfileName=profile
)["InstanceProfile"]["Arn"]

current_profile = target_info.get(
    "IamInstanceProfile", {}
).get("Arn")

require(
    not current_profile or current_profile == profile_arn,
    "Different IAM profile already attached; refusing replacement"
)

log("Target: " + target)
log("Volume: " + volume_id)
log("Root device: " + root_device)
log("DeleteOnTermination: " + str(delete_on_termination))
log("Rollback snapshot: " + snapshot_id)


def get_volume():
    return ec2.describe_volumes(
        VolumeIds=[volume_id]
    )["Volumes"][0]


def root_mapping():
    mappings = instance(target).get(
        "BlockDeviceMappings", []
    )

    for mapping in mappings:
        if mapping["DeviceName"] == root_device:
            return mapping.get("Ebs", {})

    return {}


mapping = root_mapping()

require(
    not mapping or mapping.get("VolumeId") == volume_id,
    "Target root-device mapping is occupied by another volume"
)

attachments = volume.get("Attachments", [])

require(
    len(attachments) <= 1,
    "Unexpected multiple volume attachments"
)

if attachments:
    attachment = attachments[0]

    require(
        attachment["InstanceId"] in [target, helper],
        "Recovery volume attached to unexpected instance"
    )

    require(
        attachment["State"] == "attached",
        "Volume attachment is not stable"
    )


if attachments and attachments[0]["InstanceId"] == helper:

    require(
        target_info["State"]["Name"] == "stopped",
        "Target must be stopped before root restoration"
    )

    log("===== CHECK HELPER FILESYSTEM CLEANUP =====")

    serial = volume_id.replace("-", "")

    check_script = r'''
set -euo pipefail

SERIAL="__SERIAL__"

mapfile -t DISKS < <(
    lsblk -dn -o PATH,SERIAL,TYPE |
    awk -v serial="$SERIAL" \
        '$2 == serial && $3 == "disk" {print $1}'
)

[[ ${#DISKS[@]} -eq 1 ]] || {
    echo "Unable to uniquely identify recovery disk"
    exit 1
}

DISK="${DISKS[0]}"

lsblk -o NAME,TYPE,FSTYPE,MOUNTPOINTS "$DISK"

if lsblk -nr -o MOUNTPOINTS "$DISK" |
    grep -q '[^[:space:]]'; then
    echo "ERROR: Recovery filesystem remains mounted"
    exit 1
fi

if lsblk -nr -o TYPE "$DISK" |
    grep -Eq '^(lvm|crypt|raid.*|mpath|dm)$'; then
    echo "ERROR: Active device-mapper mapping remains"
    exit 1
fi

sync
echo "RECOVERY_DISK_SAFE_TO_DETACH"
'''.replace("__SERIAL__", serial)

    result = run_ssm(helper, [check_script])

    require(
        "RECOVERY_DISK_SAFE_TO_DETACH"
        in result["StandardOutputContent"],
        "Helper cleanup verification failed"
    )

    log("===== DETACH RECOVERY VOLUME FROM HELPER =====")

    ec2.detach_volume(
        VolumeId=volume_id,
        InstanceId=helper,
        Device=attachments[0]["Device"],
        Force=False
    )

    wait_until(
        "Waiting for volume to become available",
        lambda: (
            get_volume()["State"] == "available"
            and not get_volume()["Attachments"]
        )
    )


if not root_mapping():

    require(
        instance(target)["State"]["Name"] == "stopped",
        "Target must be stopped before root attachment"
    )

    require(
        get_volume()["State"] == "available"
        and not get_volume()["Attachments"],
        "Recovery volume is not available"
    )

    log("===== RESTORE ORIGINAL ROOT VOLUME =====")

    ec2.attach_volume(
        VolumeId=volume_id,
        InstanceId=target,
        Device=root_device
    )


def root_attached():
    current = root_mapping()

    return (
        current.get("VolumeId") == volume_id
        and current.get("Status") == "attached"
    )


wait_until("Waiting for original root attachment", root_attached)

log("===== RESTORE DELETE ON TERMINATION =====")

ec2.modify_instance_attribute(
    InstanceId=target,
    BlockDeviceMappings=[
        {
            "DeviceName": root_device,
            "Ebs": {
                "VolumeId": volume_id,
                "DeleteOnTermination": delete_on_termination
            }
        }
    ]
)

wait_until(
    "Verifying original root-device settings",
    lambda: (
        root_mapping().get("VolumeId") == volume_id
        and root_mapping().get("DeleteOnTermination")
        == delete_on_termination
    )
)

log("===== ASSOCIATE RECOVERY IAM PROFILE =====")

current_profile = instance(target).get(
    "IamInstanceProfile", {}
).get("Arn")

require(
    not current_profile or current_profile == profile_arn,
    "Unexpected IAM profile; refusing replacement"
)

if not current_profile:

    associations = ec2.describe_iam_instance_profile_associations(
        Filters=[
            {
                "Name": "instance-id",
                "Values": [target]
            }
        ]
    )["IamInstanceProfileAssociations"]

    active = [
        item for item in associations
        if item["State"] in ["associating", "associated"]
    ]

    require(
        not active or (
            len(active) == 1
            and active[0]["IamInstanceProfile"]["Arn"]
            == profile_arn
        ),
        "Conflicting IAM profile association"
    )

    if not active:
        ec2.associate_iam_instance_profile(
            InstanceId=target,
            IamInstanceProfile={"Arn": profile_arn}
        )


def profile_ready():
    associations = ec2.describe_iam_instance_profile_associations(
        Filters=[
            {
                "Name": "instance-id",
                "Values": [target]
            }
        ]
    )["IamInstanceProfileAssociations"]

    return any(
        item["State"] == "associated"
        and item["IamInstanceProfile"]["Arn"] == profile_arn
        for item in associations
    )



def profile_requested():
    associations = ec2.describe_iam_instance_profile_associations(
        Filters=[{"Name": "instance-id", "Values": [target]}]
    )["IamInstanceProfileAssociations"]

    active = [
        item for item in associations
        if item["State"] in ["associating", "associated"]
    ]

    require(
        not active or (
            len(active) == 1
            and active[0]["IamInstanceProfile"]["Arn"] == profile_arn
        ),
        "Conflicting IAM profile association"
    )

    return len(active) == 1


wait_until(
    "Verifying requested IAM profile before startup",
    profile_requested,
    attempts=30,
    delay=5
)


log("===== START RECOVERED INSTANCE =====")

state = instance(target)["State"]["Name"]

require(
    state in ["stopped", "pending", "running"],
    "Unexpected target instance state: " + state
)

if state == "stopped":
    ec2.start_instances(InstanceIds=[target])

wait_until(
    "Waiting for EC2 running state",
    lambda: instance(target)["State"]["Name"] == "running"
)

log("===== CONFIRM IAM PROFILE AFTER STARTUP =====")

wait_until(
    "Waiting for IAM profile association",
    profile_ready
)


log("===== VALIDATE EC2 HEALTH =====")

ec2.get_waiter("instance_status_ok").wait(
    InstanceIds=[target],
    WaiterConfig={
        "Delay": 15,
        "MaxAttempts": 60
    }
)

log("EC2 health checks passed")

log("===== WAIT FOR SSM ONLINE =====")


def ssm_online():
    nodes = ssm.describe_instance_information(
        Filters=[
            {
                "Key": "InstanceIds",
                "Values": [target]
            }
        ]
    )["InstanceInformationList"]

    return any(
        node["InstanceId"] == target
        and node["PingStatus"] == "Online"
        for node in nodes
    )


wait_until(
    "Waiting for recovered instance SSM registration",
    ssm_online,
    attempts=90,
    delay=10
)

log("===== FUNCTIONAL SSM VALIDATION =====")

result = run_ssm(
    target,
    [
        "set -eu",
        "hostname",
        "cat /etc/os-release",
        "findmnt /",
        "systemctl is-active amazon-ssm-agent",
        "systemctl is-enabled amazon-ssm-agent",
        "rpm -q amazon-ssm-agent",
        "visudo -c",
        "echo RECOVERED_INSTANCE_VALIDATED"
    ]
)

require(
    "RECOVERED_INSTANCE_VALIDATED"
    in result["StandardOutputContent"],
    "Functional validation marker missing"
)

log("===== FINAL RECOVERY RESULT =====")

log(json.dumps({
    "target_instance_id": target,
    "root_volume_id": volume_id,
    "root_device": root_device,
    "delete_on_termination": delete_on_termination,
    "iam_instance_profile": profile_arn,
    "rollback_snapshot_id": snapshot_id,
    "ec2_status": "healthy",
    "ssm_status": "Online"
}, indent=2))

log("LINUX_SSM_RECOVERY_SUCCESS")
