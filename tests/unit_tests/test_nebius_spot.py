"""Tests for explicit Nebius spot opt-in using the public SDK."""
# pylint: disable=protected-access
from unittest import mock

import pytest

from sky import exceptions
from sky.exceptions import ProvisionUnsupportedError

pytest.importorskip('nebius')

# pylint: disable=wrong-import-position
from grpc import StatusCode
from nebius.aio import service_error

from sky.adaptors import nebius
from sky.catalog.data_fetchers import fetch_nebius
from sky.provision.nebius import utils
from sky.utils import resources_utils


@pytest.fixture
def instance_service(monkeypatch):
    service = mock.Mock()
    monkeypatch.setattr(nebius, 'sdk', lambda: None)
    monkeypatch.setattr(nebius, 'sync_call', lambda response: response)
    monkeypatch.setattr(nebius.compute(), 'InstanceServiceClient',
                        lambda _: service)
    return service


@pytest.mark.parametrize('use_spot,policy_id,expected_mode', [
    (False, None, None),
    (True, None, 'follows_spot_price'),
    (True, 'pricingpolicy-test', 'spot_pricing_policy'),
])
@pytest.mark.parametrize('node_type', ['head', 'worker'])
def test_launch_serializes_spot_opt_in(instance_service, monkeypatch, use_spot,
                                       node_type, policy_id, expected_mode):
    compute = nebius.compute()
    instance_service.get_by_name.return_value = compute.Instance(
        metadata=nebius.nebius_common().ResourceMetadata(id='instance-id'),
        status=compute.InstanceStatus(
            state=compute.InstanceStatus.InstanceState.STARTING))
    monkeypatch.setattr(utils, 'get_project_by_region', lambda _: 'project-id')
    monkeypatch.setattr(utils, 'get_subnet_id', lambda *_: 'subnet-id')

    instance_id = utils.launch(cluster_name_on_cloud='cluster',
                               node_type=node_type,
                               platform='gpu-h100-sxm',
                               preset='1gpu-16vcpu-200gb',
                               region='eu-north1',
                               image_id_or_family='computeimage-test',
                               disk_size=100,
                               user_data='',
                               associate_public_ip_address=False,
                               filesystems=[],
                               disk_tier=resources_utils.DiskTier.MEDIUM,
                               use_spot=use_spot,
                               spot_pricing_policy_id=policy_id)

    assert instance_id == 'instance-id'
    request = instance_service.create.call_args.args[0]
    restored = compute.CreateInstanceRequest.FromString(
        request.SerializeToString())
    spec = restored.spec
    assert spec.check_presence('preemptible') == use_spot
    if policy_id:
        assert spec.spot_pricing_policy.id == policy_id
    assert spec.which_field_in_oneof('pricing_model') == expected_mode
    if use_spot:
        assert spec.preemptible.on_preemption == (
            compute.PreemptibleSpec.PreemptionPolicy.STOP)
        assert spec.recovery_policy == compute.InstanceRecoveryPolicy.FAIL
    else:
        assert spec.recovery_policy == compute.InstanceRecoveryPolicy.RECOVER


@pytest.mark.parametrize('use_spot', [False, True])
def test_estimate_serializes_matching_pricing_mode(use_spot):
    request = fetch_nebius._make_estimate_batch_request('project-id',
                                                        'gpu-h100-sxm',
                                                        '1gpu-16vcpu-200gb',
                                                        use_spot)
    packed = request.resource_specs[0].spec
    restored = nebius.compute().CreateInstanceRequest.FromString(packed.value)
    assert restored.spec.check_presence('preemptible') == use_spot
    assert restored.spec.check_presence('follows_spot_price') == use_spot
    expected_mode = 'follows_spot_price' if use_spot else None
    assert restored.spec.which_field_in_oneof('pricing_model') == expected_mode


@pytest.mark.parametrize('mode', [
    'legacy', 'follows_spot_price', 'spot_pricing_policy', 'on_demand',
    'regular'
])
def test_restart_requires_existing_opt_in(instance_service, mode):
    compute = nebius.compute()
    spec = compute.InstanceSpec()
    if mode not in ('on_demand', 'regular'):
        spec.preemptible = compute.PreemptibleSpec(
            on_preemption=compute.PreemptibleSpec.PreemptionPolicy.STOP)
    if mode == 'follows_spot_price':
        spec.follows_spot_price = compute.FollowsSpotPriceSpec()
    elif mode == 'spot_pricing_policy':
        spec.spot_pricing_policy = compute.SpotPricingPolicySpec(id='policy-id')
    elif mode == 'on_demand':
        spec.on_demand = compute.OnDemandSpec()
    original_spec = spec.SerializeToString()
    stopped = compute.Instance(
        spec=spec,
        status=compute.InstanceStatus(
            state=compute.InstanceStatus.InstanceState.STOPPED))
    running = compute.Instance(
        spec=spec,
        status=compute.InstanceStatus(
            state=compute.InstanceStatus.InstanceState.RUNNING))
    instance_service.get.side_effect = [stopped, running]

    if mode == 'legacy':
        with pytest.raises(ProvisionUnsupportedError,
                           match='explicit spot pricing opt-in'):
            utils.start('instance-id', 'eu-north1')
        instance_service.start.assert_not_called()
        assert instance_service.get.call_count == 1
    else:
        utils.start('instance-id', 'eu-north1')
        instance_service.start.assert_called_once()
        assert instance_service.start.call_args.args[0].id == 'instance-id'
    instance_service.update.assert_not_called()
    instance_service.delete.assert_not_called()
    assert stopped.spec.SerializeToString() == original_spec


@pytest.mark.parametrize('action', ['create', 'start'])
@pytest.mark.parametrize('outcome', ['policy', 'capacity', 'immediate_policy'])
def test_policy_rejection_ends_attempt(instance_service, monkeypatch, action,
                                       outcome):
    compute = nebius.compute()
    common = nebius.nebius_common()
    policy_message = ("The max price in the VM's pricing policy is lower than "
                      'the current spot price.')
    message = 'Not enough resources' if outcome == 'capacity' else policy_message
    status = service_error.RequestStatusExtended(
        code=StatusCode.FAILED_PRECONDITION,
        message='',
        details=[],
        request_id='',
        trace_id='',
        service_errors=[
            common.ServiceError(service='compute',
                                code='BadResourceState',
                                bad_resource_state=common.BadResourceState(
                                    resource_id='vm', message=message))
        ])
    operation = mock.Mock()
    # A stopped VM can become visible before its operation finishes.
    operation.status.side_effect = [None, status]
    request = getattr(instance_service, action)
    if outcome == 'immediate_policy':
        request.side_effect = service_error.RequestError(status)
    else:
        request.return_value = operation
    stopped = compute.Instance(
        metadata=common.ResourceMetadata(id='vm'),
        spec=compute.InstanceSpec(
            resources=compute.ResourcesSpec(platform='gpu-h100-sxm'),
            preemptible=compute.PreemptibleSpec(),
            spot_pricing_policy=compute.SpotPricingPolicySpec(id='policy')),
        status=compute.InstanceStatus(
            state=compute.InstanceStatus.InstanceState.STOPPED,
            reconciling=False))
    instance_service.get_by_name.return_value = stopped
    instance_service.get.return_value = stopped
    monkeypatch.setattr(utils.time, 'sleep', lambda _: None)
    monkeypatch.setattr(utils, 'get_project_by_region', lambda _: 'project')
    monkeypatch.setattr(utils, 'get_subnet_id', lambda *_: 'subnet')

    expected_error = (RuntimeError if outcome == 'capacity' else
                      exceptions.SpotPriceAboveCapError)
    with pytest.raises(expected_error) as error:
        if action == 'start':
            utils.start('vm', 'eu-north1')
        else:
            utils.launch(cluster_name_on_cloud='cluster',
                         node_type='head',
                         platform='gpu-h100-sxm',
                         preset='1gpu-16vcpu-200gb',
                         region='eu-north1',
                         image_id_or_family='computeimage-test',
                         disk_size=100,
                         user_data='',
                         associate_public_ip_address=False,
                         filesystems=[],
                         disk_tier=resources_utils.DiskTier.MEDIUM,
                         use_spot=True,
                         spot_pricing_policy_id='policy')
    if outcome == 'capacity':
        assert message in str(error.value)
    else:
        assert str(error.value) == (
            'The current spot price exceeds the cap for Nebius pricing policy '
            'policy on gpu-h100-sxm in eu-north1.')
    request.assert_called_once()
    instance_service.list_operations_by_parent.assert_not_called()
    if outcome != 'immediate_policy':
        assert operation.update.call_count == 2


@pytest.mark.parametrize(
    'service,message',
    [
        ('compute', 'pricing policy not found by id "pricingpolicy-x"'),
        # A policy ID from another region, or a malformed one.
        ('api-gateway',
         'ID "pricingpolicy-x" does not belong to the target region'),
    ])
def test_invalid_policy_id_is_policy_error(service, message):
    common = nebius.nebius_common()
    violation = common.BadRequest.Violation(field='spec.spot_pricing_policy.id',
                                            message=message)
    status = service_error.RequestStatusExtended(
        code=StatusCode.INVALID_ARGUMENT,
        message='invalid request',
        details=[],
        request_id='',
        trace_id='',
        service_errors=[
            common.ServiceError(
                service=service,
                code='BadRequest',
                bad_request=common.BadRequest(violations=[violation]))
        ])
    with pytest.raises(exceptions.ProvisionPolicyError) as error:
        utils._raise_if_pricing_policy_rejected(status, 'pricingpolicy-x',
                                                'gpu-h100-sxm', 'eu-north1')
    # Not retried as a price above the cap.
    assert type(error.value) is exceptions.ProvisionPolicyError  # pylint: disable=unidiomatic-typecheck
    assert str(error.value) == message


def test_restart_waits_for_running_after_operation_succeeds(
        instance_service, monkeypatch):
    compute = nebius.compute()
    spec = compute.InstanceSpec(
        follows_spot_price=compute.FollowsSpotPriceSpec(),
        preemptible=compute.PreemptibleSpec())
    stopped = compute.Instance(
        spec=spec,
        status=compute.InstanceStatus(
            state=compute.InstanceStatus.InstanceState.STOPPED))
    running = compute.Instance(
        spec=spec,
        status=compute.InstanceStatus(
            state=compute.InstanceStatus.InstanceState.RUNNING))
    instance_service.get.side_effect = [stopped, stopped, running]
    operation = instance_service.start.return_value
    operation.status.return_value = mock.Mock(code=StatusCode.OK)
    monkeypatch.setattr(utils.time, 'sleep', lambda _: None)

    utils.start('vm', 'eu-north1')

    instance_service.start.assert_called_once()
    assert instance_service.get.call_count == 3
