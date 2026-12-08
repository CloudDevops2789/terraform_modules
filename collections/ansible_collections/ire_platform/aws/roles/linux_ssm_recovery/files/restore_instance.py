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

require(target_info['Placement']['AvailabilityZone'] == helper_info['Placement']['AvailabilityZone'], 'AZ mismatch')
volumes = [v for page in ec2.get_paginator('describe_volumes').paginate(Filters=[
    {'Name': 'tag:IRERecoveryTarget', 'Values': [target]},
    {'Name': 'tag:IRERecoveryHelper', 'Values': [helper]}
]) for v in page['Volumes']]
require(volumes, 'No recovery volumes found')
all_target_volumes = [v for page in ec2.get_paginator('describe_volumes').paginate(Filters=[{'Name': 'tag:IRERecoveryTarget', 'Values': [target]}]) for v in page['Volumes']]
require({v['VolumeId'] for v in volumes} == {v['VolumeId'] for v in all_target_volumes}, 'Target recovery metadata spans multiple helpers')
records = []
for v in volumes:
    vt = {x['Key']: x['Value'] for x in v.get('Tags', [])}
    require(vt.get('IRERecoveryPhase') in ('remediated', 'restored'), 'JT 02 success metadata missing: ' + v['VolumeId'])
    device = vt['IREOriginalRootDevice']
    deletion = vt['IREOriginalDeleteOnTermination']
    require(deletion in ('true', 'false'), 'Invalid DeleteOnTermination metadata')
    require(v['AvailabilityZone'] == target_info['Placement']['AvailabilityZone'] and not v.get('MultiAttachEnabled', False), 'Invalid recovery EBS')
    snap = ec2.describe_snapshots(SnapshotIds=[vt['IRERollbackSnapshot']])['Snapshots'][0]
    require(snap['State'] == 'completed' and snap['VolumeId'] == v['VolumeId'], 'Invalid rollback snapshot')
    a = v.get('Attachments', [])
    require(len(a) <= 1 and all(x['InstanceId'] in (target, helper) and x['State'] == 'attached' for x in a), 'Unexpected EBS attachment')
    require(not a or a[0]['InstanceId'] != target or a[0]['Device'] == device, 'Original attachment mismatch')
    records.append((v['VolumeId'], device, deletion == 'true', snap['SnapshotId'], a))
require(len({r[1] for r in records}) == len(records), 'Duplicate original device')
roots = [r for r in records if r[1] == target_info['RootDeviceName']]
require(len(roots) == 1, 'Expected exactly one original root device')
profile_arn = iam.get_instance_profile(InstanceProfileName=profile)['InstanceProfile']['Arn']
current_profile = target_info.get('IamInstanceProfile', {}).get('Arn')
require(not current_profile or current_profile == profile_arn, 'Different IAM profile attached')

def mapping(device):
    return next((m['Ebs'] for m in instance(target).get('BlockDeviceMappings', []) if m['DeviceName'] == device and 'Ebs' in m), {})

def get_volume(i):
    return ec2.describe_volumes(VolumeIds=[i])['Volumes'][0]

for volume_id, device, deletion, snap, attachments in records:
    current = mapping(device)
    require(not current or current['VolumeId'] == volume_id, 'Original device occupied: ' + device)
    if not attachments or attachments[0]['InstanceId'] == helper:
        require(target_info['State']['Name'] == 'stopped', 'Target must be stopped before restoring EBS')
# Validate every transferred disk before detaching any of them.
for volume_id, device, deletion, snap, attachments in records:
    if not attachments or attachments[0]['InstanceId'] != helper:
        continue
    serial = volume_id.replace('-', '')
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

for volume_id, device, deletion, snap, attachments in records:
    current = mapping(device)
    if not current:
        require(instance(target)['State']['Name'] == 'stopped', 'Target must remain stopped')
        a = get_volume(volume_id).get('Attachments', [])
        if a:
            require(len(a) == 1 and a[0]['InstanceId'] == helper and a[0]['State'] == 'attached', 'Unexpected attachment')
            ec2.detach_volume(VolumeId=volume_id, InstanceId=helper, Device=a[0]['Device'], Force=False)
            wait_until('Waiting for available EBS ' + volume_id, lambda: get_volume(volume_id)['State'] == 'available' and not get_volume(volume_id)['Attachments'])
        require(get_volume(volume_id)['State'] == 'available', 'EBS not available')
        ec2.attach_volume(VolumeId=volume_id, InstanceId=target, Device=device)
    wait_until('Waiting for original attachment ' + volume_id, lambda: mapping(device).get('VolumeId') == volume_id and mapping(device).get('Status') == 'attached')
    if mapping(device).get('DeleteOnTermination') != deletion:
        ec2.modify_instance_attribute(InstanceId=target, BlockDeviceMappings=[{'DeviceName': device, 'Ebs': {'VolumeId': volume_id, 'DeleteOnTermination': deletion}}])
    wait_until('Verifying original settings ' + volume_id, lambda: mapping(device).get('VolumeId') == volume_id and mapping(device).get('DeleteOnTermination') == deletion)
volume_id, root_device, delete_on_termination, snapshot_id, _ = roots[0]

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


for vid, device, deletion, _, _ in records:
    current = mapping(device)
    require(current.get("VolumeId") == vid and current.get("Status") == "attached" and current.get("DeleteOnTermination") == deletion, "Final mapping validation failed: " + vid)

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

def collect_ssm_registration_diagnostics():
    """Collect read-only AWS diagnostics without masking recovery failure."""

    log("===== SSM REGISTRATION FAILURE DIAGNOSTICS =====")

    def collect(label, operation):
        log("----- " + label + " -----")
        try:
            result = operation()
            log(json.dumps(result, indent=2, default=str))
            return result
        except Exception as exc:
            log("Diagnostic unavailable: " + str(exc))
            return None

    def instance_summary():
        info = instance(target)
        return {
            "InstanceId": info["InstanceId"],
            "State": info.get("State"),
            "VpcId": info.get("VpcId"),
            "SubnetId": info.get("SubnetId"),
            "PrivateIpAddress": info.get("PrivateIpAddress"),
            "PublicIpAddress": info.get("PublicIpAddress"),
            "SecurityGroups": info.get("SecurityGroups", []),
            "IamInstanceProfile": info.get("IamInstanceProfile"),
            "MetadataOptions": info.get("MetadataOptions")
        }

    collect("EC2 instance configuration", instance_summary)

    collect(
        "EC2 health status",
        lambda: ec2.describe_instance_status(
            InstanceIds=[target],
            IncludeAllInstances=True
        )["InstanceStatuses"]
    )

    collect(
        "IAM instance profile associations",
        lambda: ec2.describe_iam_instance_profile_associations(
            Filters=[
                {"Name": "instance-id", "Values": [target]}
            ]
        )["IamInstanceProfileAssociations"]
    )

    collect(
        "Requested IAM instance profile and roles",
        lambda: iam.get_instance_profile(
            InstanceProfileName=profile
        )["InstanceProfile"]
    )

    collect(
        "SSM managed node registration",
        lambda: ssm.describe_instance_information(
            Filters=[
                {"Key": "InstanceIds", "Values": [target]}
            ]
        )["InstanceInformationList"]
    )

    collect(
        "VPC DNS resolution",
        lambda: ec2.describe_vpc_attribute(
            VpcId=expected_vpc,
            Attribute="enableDnsSupport"
        )
    )

    collect(
        "VPC DNS hostnames",
        lambda: ec2.describe_vpc_attribute(
            VpcId=expected_vpc,
            Attribute="enableDnsHostnames"
        )
    )

    def endpoint_summary():
        region = ec2.meta.region_name
        endpoints = [
            endpoint
            for page in ec2.get_paginator(
                "describe_vpc_endpoints"
            ).paginate(
                Filters=[
                    {"Name": "vpc-id", "Values": [expected_vpc]},
                    {
                        "Name": "service-name",
                        "Values": [
                            "com.amazonaws." + region + ".ssm",
                            "com.amazonaws." + region + ".ssmmessages",
                            "com.amazonaws." + region + ".ec2messages"
                        ]
                    }
                ]
            )
            for endpoint in page["VpcEndpoints"]
        ]

        return [
            {
                "VpcEndpointId": endpoint.get("VpcEndpointId"),
                "ServiceName": endpoint.get("ServiceName"),
                "State": endpoint.get("State"),
                "PrivateDnsEnabled": endpoint.get("PrivateDnsEnabled"),
                "SubnetIds": endpoint.get("SubnetIds"),
                "Groups": endpoint.get("Groups"),
                "NetworkInterfaceIds": endpoint.get("NetworkInterfaceIds")
            }
            for endpoint in endpoints
        ]

    endpoints = collect("SSM VPC endpoints", endpoint_summary)

    def security_groups():
        group_ids = {
            group["GroupId"]
            for group in instance(target).get("SecurityGroups", [])
        }

        for endpoint in endpoints or []:
            group_ids.update(
                group["GroupId"]
                for group in endpoint.get("Groups") or []
            )

        if not group_ids:
            return []

        return [
            group
            for page in ec2.get_paginator(
                "describe_security_groups"
            ).paginate(GroupIds=sorted(group_ids))
            for group in page["SecurityGroups"]
        ]

    collect("Target and endpoint security groups", security_groups)

    def subnet_routes():
        subnet = instance(target)["SubnetId"]

        routes = ec2.describe_route_tables(
            Filters=[
                {"Name": "association.subnet-id", "Values": [subnet]}
            ]
        )["RouteTables"]

        if routes:
            return routes

        return ec2.describe_route_tables(
            Filters=[
                {"Name": "vpc-id", "Values": [expected_vpc]},
                {"Name": "association.main", "Values": ["true"]}
            ]
        )["RouteTables"]

    collect("Target subnet route table", subnet_routes)

    collect(
        "Target subnet network ACL",
        lambda: ec2.describe_network_acls(
            Filters=[
                {
                    "Name": "association.subnet-id",
                    "Values": [instance(target)["SubnetId"]]
                }
            ]
        )["NetworkAcls"]
    )

    log("===== SSM REGISTRATION TROUBLESHOOTING =====")
    log("Verify the following:")
    log("1. SSM Agent service startup and agent logs.")
    log("2. IAM role permissions for Systems Manager.")
    log("3. Instance access to IMDS credentials.")
    log("4. DNS resolution of regional SSM endpoints.")
    log("5. HTTPS TCP/443 connectivity to required endpoints.")
    log("6. Endpoint policies, security groups, routes and network ACLs.")
    log("7. Transit Gateway and inspection firewall policies, if applicable.")
    log("8. Restored guest operating system network configuration.")
    log("AWS-side inventory does not prove guest-level connectivity.")
    log("Missing local VPC endpoints may be valid with centralized endpoints.")
    log("Target and rollback snapshots have been retained.")
    log("===== END SSM REGISTRATION FAILURE DIAGNOSTICS =====")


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


try:
    wait_until(
        "Waiting for recovered instance SSM registration",
        ssm_online,
        attempts=90,
        delay=10
    )
except RuntimeError as exc:
    if str(exc) == "Timeout: Waiting for recovered instance SSM registration":
        try:
            collect_ssm_registration_diagnostics()
        except Exception as diagnostic_error:
            log("Diagnostic collection failed: " + str(diagnostic_error))
    raise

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
    "restored_volumes": [{"volume_id": r[0], "device": r[1], "delete_on_termination": r[2], "snapshot": r[3]} for r in records],
    "ec2_status": "healthy",
    "ssm_status": "Online"
}, indent=2))

ec2.create_tags(Resources=[r[0] for r in records], Tags=[{'Key': 'IRERecoveryPhase', 'Value': 'restored'}])
log("LINUX_SSM_RECOVERY_SUCCESS")
