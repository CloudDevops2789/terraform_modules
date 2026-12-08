"""Prepare root and explicitly authorized system EBS volumes for offline recovery."""
import json
import re
import sys
import time

import boto3

cfg = json.load(sys.stdin)
ec2 = boto3.client('ec2')
ssm = boto3.client('ssm')
target, helper = cfg['target'], cfg['helper']


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def log(message):
    print(message, flush=True)


def instance(i):
    return ec2.describe_instances(InstanceIds=[i])['Reservations'][0]['Instances'][0]


def volume(i):
    return ec2.describe_volumes(VolumeIds=[i])['Volumes'][0]


def tags(v):
    return {t['Key']: t['Value'] for t in v.get('Tags', [])}


def tagged(key, value):
    return [v for p in ec2.get_paginator('describe_volumes').paginate(
        Filters=[{'Name': 'tag:' + key, 'Values': [value]}]) for v in p['Volumes']]


def wait(description, predicate, timeout):
    log(description)
    end = time.monotonic() + int(timeout)
    while True:
        if predicate():
            return
        if time.monotonic() >= end:
            raise RuntimeError('Timeout: ' + description)
        time.sleep(5)


def tag(i, values):
    ec2.create_tags(Resources=[i], Tags=[{'Key': k, 'Value': str(v)} for k, v in values.items()])


def mappings(i):
    return {m['Ebs']['VolumeId']: m for m in instance(i).get('BlockDeviceMappings', []) if 'Ebs' in m}


require(target != helper, 'Target and helper must differ')
t, h = instance(target), instance(helper)
require(t['RootDeviceType'] == 'ebs' and h['RootDeviceType'] == 'ebs', 'EBS-backed instances required')
require(t['VpcId'] == h['VpcId'] == cfg['vpc'], 'Unexpected VPC')
require(t['Placement']['AvailabilityZone'] == h['Placement']['AvailabilityZone'], 'AZ mismatch')
require(t['State']['Name'] in ('running', 'stopping', 'stopped') and h['State']['Name'] == 'running', 'Unexpected instance state')
require(t['Architecture'] == h['Architecture'], 'Helper and target architecture differ')
require(any(n['PingStatus'] == 'Online' for n in ssm.describe_instance_information(Filters=[{'Key': 'InstanceIds', 'Values': [helper]}])['InstanceInformationList']), 'Helper SSM is not online')
root_device = t['RootDeviceName']
target_maps = mappings(target)
helper_maps = mappings(helper)
existing = {v['VolumeId']: v for v in tagged('IRERecoveryTarget', target)}
for v in existing.values():
    require(tags(v).get('IRERecoveryHelper') == helper, 'Recovery belongs to a different helper')
    require(tags(v).get('IRERecoveryPhase') != 'restored', 'Completed recovery metadata exists; archive/reset it through approved procedure before new recovery')
    require(tags(v).get('IRERecoveryPhase') != 'remediated', 'Recovery already remediated; proceed to JT 03 instead')
for v in tagged('IRERecoveryHelper', helper):
    vt = tags(v)
    if vt.get('IRERecoveryTarget') != target:
        require(vt.get('IRERecoveryPhase') == 'restored' and not any(a['InstanceId'] == helper for a in v.get('Attachments', [])), 'Helper reserved by another recovery; resolve it first')
roots = {i for i, m in target_maps.items() if m['DeviceName'] == root_device}
roots |= {i for i, v in existing.items() if tags(v).get('IREOriginalRootDevice') == root_device}
require(len(roots) == 1, 'Cannot uniquely identify recovery root')
root = next(iter(roots))
extra = cfg.get('system_volumes', [])
require(isinstance(extra, list) and all(isinstance(i, str) and re.fullmatch(r'vol-(?:[0-9a-f]{8}|[0-9a-f]{17})', i) for i in extra), 'recovered_system_volume_ids must be a list of EBS IDs')
require(len(set(extra)) == len(extra) and root not in extra, 'Duplicate system volume or root included in system volume list')
selected = [root] + sorted((set(extra) | set(existing)) - {root})
require(set(selected) <= set(target_maps) | set(existing), 'Selected EBS is not owned by this recovery target')
require(all(m['DeviceName'] == h['RootDeviceName'] or i in selected for i, m in helper_maps.items()), 'Helper contains unrelated EBS; use a dedicated helper')
records = []
for i in selected:
    v = volume(i)
    vt = tags(v)
    require(v['AvailabilityZone'] == t['Placement']['AvailabilityZone'] and not v.get('MultiAttachEnabled', False), 'Invalid EBS AZ or MultiAttach: ' + i)
    a = v.get('Attachments', [])
    require(len(a) <= 1 and all(x['InstanceId'] in (target, helper) and x['State'] == 'attached' for x in a), 'Unexpected attachment: ' + i)
    if i in existing:
        device = vt['IREOriginalRootDevice']
        deletion = vt['IREOriginalDeleteOnTermination']
        power = vt['IREOriginalPowerState']
        require(deletion in ('true', 'false'), 'Invalid original deletion setting: ' + i)
        require(vt.get('IRERollbackSnapshot'), 'Missing rollback snapshot metadata: ' + i)
    else:
        require(i in target_maps and len(a) == 1 and a[0]['InstanceId'] == target, 'Unapproved or detached EBS: ' + i)
        require(not vt.get('IRERecoveryTarget'), 'EBS already has recovery ownership: ' + i)
        m = target_maps[i]
        device, deletion, power = m['DeviceName'], str(m['Ebs']['DeleteOnTermination']).lower(), t['State']['Name']
    require((i == root) == (device == root_device), 'Invalid original device: ' + i)
    require(not a or a[0]['InstanceId'] != target or a[0]['Device'] == device, 'Original mapping changed: ' + i)
    records.append((i, device, deletion, power, vt))
require(len({r[1] for r in records}) == len(records), 'Duplicate original device mapping')
occupied = {m['DeviceName'].replace('/dev/xvd', '/dev/sd') for m in helper_maps.values()}
free = [d for d in cfg['devices'] if d not in occupied]
require(len(free) >= sum(i not in helper_maps for i in selected), 'Insufficient helper attachment slots')
if t['State']['Name'] == 'running':
    ec2.stop_instances(InstanceIds=[target])
wait('Waiting for stopped target', lambda: instance(target)['State']['Name'] == 'stopped', cfg['instance_timeout'])
# Complete every rollback snapshot before moving any new volume.
for i, device, deletion, power, vt in records:
    snap = vt.get('IRERollbackSnapshot')
    if not snap:
        snap = ec2.create_snapshot(VolumeId=i, Description='IRE offline SSM recovery rollback', TagSpecifications=[{'ResourceType': 'snapshot', 'Tags': [{'Key': 'Purpose', 'Value': 'OfflineSSMRecoveryRollback'}, {'Key': 'RecoveryInstanceId', 'Value': target}]}])['SnapshotId']
        tag(i, {'IRERecoveryTarget': target, 'IRERecoveryHelper': helper, 'IREOriginalRootDevice': device, 'IREOriginalDeleteOnTermination': deletion, 'IREOriginalPowerState': power, 'IRERollbackSnapshot': snap, 'IRERecoveryPhase': 'preparing'})
    def ready():
        s = ec2.describe_snapshots(SnapshotIds=[snap])['Snapshots'][0]
        require(s['VolumeId'] == i and s['State'] not in ('error', 'recoverable', 'recovering'), 'Invalid rollback snapshot: ' + snap)
        return s['State'] == 'completed'
    wait('Waiting for snapshot ' + snap, ready, cfg['snapshot_timeout'])
for i, device, deletion, power, vt in records:
    require(instance(target)['State']['Name'] == 'stopped', 'Target must remain stopped')
    a = volume(i).get('Attachments', [])
    if a and a[0]['InstanceId'] == target:
        ec2.detach_volume(VolumeId=i, InstanceId=target, Device=device, Force=False)
        wait('Waiting for available EBS ' + i, lambda: volume(i)['State'] == 'available' and not volume(i)['Attachments'], cfg['volume_timeout'])
        a = []
    if not a:
        require(volume(i)['State'] == 'available', 'EBS not available: ' + i)
        slot = free.pop(0)
        ec2.attach_volume(VolumeId=i, InstanceId=helper, Device=slot)
    wait('Waiting for helper attachment ' + i, lambda: any(x['InstanceId'] == helper and x['State'] == 'attached' for x in volume(i)['Attachments']), cfg['volume_timeout'])
    a = volume(i)['Attachments'][0]
    ec2.modify_instance_attribute(InstanceId=helper, BlockDeviceMappings=[{'DeviceName': a['Device'], 'Ebs': {'VolumeId': i, 'DeleteOnTermination': False}}])
    tag(i, {'IRERecoveryPhase': 'prepared'})
    log('Prepared ' + i + ' original device ' + device)
log('RECOVERY_VOLUMES_PREPARED')
