"""End-to-end check of the groups path, without a server."""
from sky import models
from sky.schemas.api import responses
from sky.server import common


def test_parse_groups_distinguishes_absent_from_empty():
    assert models.parse_groups(None) is None  # IdP asserted nothing
    assert models.parse_groups('') == []  # asserted "no groups"
    assert models.parse_groups('a,b') == ['a', 'b']
    assert models.parse_groups(' a , , b ') == ['a', 'b']


def test_user_carries_groups():
    u = models.User(id='abc', name='x@y.com', groups=['vision'])
    assert u.groups == ['vision']
    assert models.User(id='abc').groups is None


def test_groups_not_persisted_in_to_dict():
    """Group membership belongs to the IdP; a stored copy goes stale silently."""
    assert 'groups' not in models.User(id='a', groups=['x']).to_dict()


def test_health_response_does_not_serialize_groups():
    response = responses.APIHealthResponse(
        status=common.ApiServerStatus.HEALTHY,
        user=models.User(id='a', groups=['x']))
    assert response.model_dump()['user'] == {
        'id': 'a',
        'name': None,
        'user_type': None,
        'preferred_workspace': None
    }
