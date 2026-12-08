import boto3
import json
import sys
import time

config = json.load(sys.stdin)

target = config["target"]
profile = config["profile"]
expected_vpc = config["vpc"]
registration_timeout = int(config["registration_timeout"])
poll_interval = int(config["poll_interval"])

ec2 = boto3.client("ec2")
iam = boto3.client("iam")
ssm = boto3.client("ssm")


def log(message):
    print(message, flush=True)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def instance():
    return ec2.describe_instances(
        InstanceIds=[target]
    )["Reservations"][0]["Instances"][0]


def wait_until(description, check, timeout):
    log(description)
    deadline = time.monotonic() + timeout

    while True:
        result = check()

        if result:
            return result

        remaining = deadline - time.monotonic()

        if remaining <= 0:
            raise RuntimeError("Timeout: " + description)

        time.sleep(min(poll_interval, remaining))


def active_associations():
    associations = ec2.describe_iam_instance_profile_associations(
        Filters=[
            {"Name": "instance-id", "Values": [target]}
        ]
    )["IamInstanceProfileAssociations"]

    return [
        association for association in associations
        if association["State"] in ("associating", "associated")
    ]


def ssm_node():
    nodes = ssm.describe_instance_information(
        Filters=[
            {"Key": "InstanceIds", "Values": [target]}
        ]
    )["InstanceInformationList"]

    return next(
        (
            node for node in nodes
            if node["InstanceId"] == target
        ),
        None
    )


def ssm_online():
    node = ssm_node()

    if node and node.get("PingStatus") == "Online":
        return node

    return None


def diagnostics():
    log("===== SSM BOOTSTRAP DIAGNOSTICS =====")

    checks = {
        "EC2 configuration": lambda: {
            key: value
            for key, value in instance().items()
            if key in (
                "InstanceId",
                "State",
                "VpcId",
                "SubnetId",
                "IamInstanceProfile",
                "MetadataOptions",
                "SecurityGroups"
            )
        },
        "IAM profile associations": active_associations,
        "SSM managed node": ssm_node
    }

    for name, operation in checks.items():
        log(name)

        try:
            log(json.dumps(
                operation(),
                indent=2,
                default=str
            ))
        except Exception as exc:
            log("Diagnostic unavailable: " + str(exc))

    log("Verify SSM Agent installation and service status.")
    log("Verify IAM role permissions and IMDS access.")
    log("Verify regional SSM endpoint connectivity and DNS.")
    log("AWS-side inventory does not prove guest connectivity.")


require(
    registration_timeout > 0 and poll_interval > 0,
    "Invalid registration timeout or polling interval"
)

log("===== DISCOVER RECOVERED INSTANCE =====")

info = instance()

require(
    info["VpcId"] == expected_vpc,
    "Target instance belongs to an unexpected VPC"
)

require(
    info["State"]["Name"] in ("running", "stopped", "pending"),
    "Unsupported EC2 instance state"
)

log("Target: " + target)
log("VPC: " + info["VpcId"])
log("Power state: " + info["State"]["Name"])

log("===== VALIDATE REQUESTED INSTANCE PROFILE =====")

requested_profile = iam.get_instance_profile(
    InstanceProfileName=profile
)["InstanceProfile"]

profile_arn = requested_profile["Arn"]

require(
    len(requested_profile.get("Roles", [])) == 1,
    "Requested instance profile must contain an IAM role"
)

current_profile = info.get(
    "IamInstanceProfile", {}
).get("Arn")

require(
    not current_profile or current_profile == profile_arn,
    "Conflicting instance profile; automatic replacement refused"
)

associations = active_associations()

require(
    len(associations) <= 1,
    "Multiple active instance profile associations found"
)

if associations:
    require(
        associations[0]["IamInstanceProfile"]["Arn"] == profile_arn,
        "Conflicting instance profile association"
    )

if not current_profile and not associations:
    log("Associating requested IAM instance profile")

    ec2.associate_iam_instance_profile(
        InstanceId=target,
        IamInstanceProfile={"Arn": profile_arn}
    )
else:
    log("Requested instance profile already present or associating")


def profile_requested():
    associations = active_associations()

    require(
        len(associations) <= 1,
        "Multiple active profile associations found"
    )

    if not associations:
        return False

    require(
        associations[0]["IamInstanceProfile"]["Arn"] == profile_arn,
        "Unexpected instance profile association"
    )

    return True


wait_until(
    "Waiting for requested IAM profile association",
    profile_requested,
    timeout=180
)

log("===== ENSURE INSTANCE IS RUNNING =====")

state = instance()["State"]["Name"]

if state == "stopped":
    ec2.start_instances(InstanceIds=[target])
    log("Started recovered instance")
else:
    require(
        state in ("running", "pending"),
        "Unexpected instance state: " + state
    )
    log("Instance already running or starting")

wait_until(
    "Waiting for EC2 running state",
    lambda: instance()["State"]["Name"] == "running",
    timeout=600
)


def profile_ready():
    return any(
        association["State"] == "associated"
        and association["IamInstanceProfile"]["Arn"] == profile_arn
        for association in active_associations()
    )


wait_until(
    "Confirming IAM profile association after startup",
    profile_ready,
    timeout=600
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

log("===== WAIT FOR SSM REGISTRATION =====")

try:
    node = wait_until(
        "Waiting for recovered instance SSM registration",
        ssm_online,
        timeout=registration_timeout
    )
except Exception:
    try:
        diagnostics()
    except Exception as exc:
        log("Diagnostic collection failed: " + str(exc))
    raise

platform = node.get("PlatformType")

log("SSM registration successful")
log("Platform: " + str(platform))
log("Operating system: " + str(node.get("PlatformName")))
log("Agent version: " + str(node.get("AgentVersion")))

log("===== FUNCTIONAL SSM VALIDATION =====")

if platform == "Windows":
    document = "AWS-RunPowerShellScript"

    commands = [
        '$ErrorActionPreference = "Stop"',
        'hostname',
        '$service = Get-Service -Name AmazonSSMAgent',
        '$service | Format-List Name, Status',
        'if ($service.Status -ne "Running") { throw "SSM Agent is not running" }',
        'whoami',
        'Write-Output "SSM_BOOTSTRAP_VALIDATED"'
    ]

elif platform == "Linux":
    document = "AWS-RunShellScript"

    commands = [
        "set -eu",
        "hostname",
        "cat /etc/os-release",
        "systemctl is-active amazon-ssm-agent",
        "whoami",
        "echo SSM_BOOTSTRAP_VALIDATED"
    ]

else:
    raise RuntimeError(
        "Unsupported SSM platform: " + str(platform)
    )

command_id = ssm.send_command(
    InstanceIds=[target],
    DocumentName=document,
    TimeoutSeconds=120,
    Parameters={
        "commands": commands,
        "executionTimeout": ["120"]
    }
)["Command"]["CommandId"]

log("SSM command ID: " + command_id)


def command_completed():
    try:
        result = ssm.get_command_invocation(
            CommandId=command_id,
            InstanceId=target
        )
    except ssm.exceptions.InvocationDoesNotExist:
        return None

    if result["Status"] in (
        "Pending",
        "InProgress",
        "Delayed",
        "Cancelling"
    ):
        return None

    log(result.get("StandardOutputContent", ""))
    log(result.get("StandardErrorContent", ""))

    require(
        result["Status"] == "Success"
        and result["ResponseCode"] == 0,
        "Functional SSM validation failed: " + result["Status"]
    )

    return result


result = wait_until(
    "Waiting for functional SSM command",
    command_completed,
    timeout=300
)

require(
    "SSM_BOOTSTRAP_VALIDATED" in result["StandardOutputContent"],
    "Functional validation marker missing"
)

log("===== FINAL BOOTSTRAP RESULT =====")

log(json.dumps({
    "target_instance_id": target,
    "instance_profile": profile_arn,
    "platform": platform,
    "platform_name": node.get("PlatformName"),
    "agent_version": node.get("AgentVersion"),
    "ec2_status": "healthy",
    "ssm_status": "Online",
    "command_id": command_id,
    "functional_validation": "successful"
}, indent=2))

log("SSM_BOOTSTRAP_SUCCESS")
