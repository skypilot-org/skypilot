"""Tests for the create_instance() arguments sky.provision.vast.utils.launch
sends, across the vastai-sdk signatures in use."""
from typing import Any, Dict, Optional

import pytest

from sky.adaptors import vast as vast_adaptor
from sky.provision.vast import utils


class _FakeSdk:
    """Offer search and instance lookup shared by every fake SDK version."""

    def __init__(self):
        self.created: Optional[Dict[str, Any]] = None
        self.client = type('Client', (), {'api_key': 'test-key'})()

    def search_offers(self, query):
        del query
        return [{'id': 123, 'min_bid': 0.2, 'dph_total': 0.5}]

    def show_instance(self, id):  # pylint: disable=redefined-builtin
        return {'id': id}

    def _record(self, **kwargs):
        self.created = kwargs
        return {'success': True, 'new_contract': 456}


class _Sdk0x(_FakeSdk):
    """vastai-sdk 0.x: explicit parameters, no runtype, no **kwargs."""

    def create_instance(
            self,
            id,  # pylint: disable=redefined-builtin
            image=None,
            disk=10,
            env=None,
            price=None,
            label=None,
            onstart_cmd=None,
            login=None,
            template_hash=None):
        return self._record(id=id,
                            image=image,
                            disk=disk,
                            env=env,
                            price=price,
                            label=label,
                            onstart_cmd=onstart_cmd,
                            login=login,
                            template_hash=template_hash)


class _Sdk1Kwargs(_FakeSdk):
    """vastai-sdk 1.0.0-1.5.5: explicit parameters plus **kwargs."""

    def create_instance(self, id, **kwargs):  # pylint: disable=redefined-builtin
        return self._record(id=id, **kwargs)


class _Sdk1Strict(_FakeSdk):
    """vastai-sdk 1.5.6+: explicit parameters including runtype, no
    **kwargs."""

    def create_instance(
            self,
            id,  # pylint: disable=redefined-builtin
            image=None,
            disk=10,
            env=None,
            price=None,
            label=None,
            onstart_cmd=None,
            login=None,
            template_hash=None,
            runtype=None):
        return self._record(id=id,
                            image=image,
                            disk=disk,
                            env=env,
                            price=price,
                            label=label,
                            onstart_cmd=onstart_cmd,
                            login=login,
                            template_hash=template_hash,
                            runtype=runtype)


@pytest.fixture(name='use_sdk')
def use_sdk_fixture(monkeypatch):

    def _use(cls):
        sdk = cls()
        monkeypatch.setattr(vast_adaptor, '_vast_sdk', sdk)
        return sdk

    return _use


def _launch(create_instance_kwargs=None, preemptible=False):
    return utils.launch(name='c-head',
                        instance_type='1x-RTX_5090-32-65536',
                        region='Denmark, DK, EU',
                        disk_size=100,
                        image_name='img',
                        ports=None,
                        preemptible=preemptible,
                        secure_only=False,
                        create_instance_kwargs=create_instance_kwargs,
                        ssh_public_key='ssh-ed25519 AAAA test')


@pytest.mark.parametrize('cls', [_Sdk1Kwargs, _Sdk1Strict])
def test_requests_ssh_runtype_on_1x(use_sdk, cls):
    sdk = use_sdk(cls)
    assert _launch() == 456
    assert sdk.created['runtype'] == 'ssh'
    assert sdk.created['id'] == 123


def test_0x_gets_no_runtype_argument(use_sdk):
    # 0.x has no runtype parameter (it sends 'ssh' itself); passing one
    # would raise TypeError.
    sdk = use_sdk(_Sdk0x)
    assert _launch() == 456
    assert 'runtype' not in sdk.created


def test_user_runtype_wins(use_sdk):
    sdk = use_sdk(_Sdk1Strict)
    _launch({'runtype': 'ssh_proxy'})
    assert sdk.created['runtype'] == 'ssh_proxy'


@pytest.mark.parametrize('cls', [_Sdk0x, _Sdk1Kwargs, _Sdk1Strict])
@pytest.mark.parametrize('key', ['template_hash', 'template_hash_id'])
def test_template_passes_only_template_hash(use_sdk, cls, key):
    sdk = use_sdk(cls)
    assert _launch({key: 'abc'}) == 456
    assert sdk.created['template_hash'] == 'abc'
    assert 'template_hash_id' not in sdk.created
    # The template brings its own runtype.
    assert sdk.created.get('runtype') is None


@pytest.mark.parametrize('cls', [_Sdk0x, _Sdk1Kwargs, _Sdk1Strict])
def test_spot_bid_is_sent_as_price(use_sdk, cls):
    sdk = use_sdk(cls)
    _launch(preemptible=True)
    assert sdk.created['price'] == 0.2


class _Sdk1Modes(_FakeSdk):
    """vastai-sdk 1.5.6+ with its launch-mode options. Resolves the mode the
    way the SDK's resolve_runtype() does, so a conflicting runtype raises."""

    def create_instance(  # pylint: disable=redefined-builtin
            self,
            id,
            image=None,
            disk=10,
            env=None,
            price=None,
            label=None,
            onstart_cmd=None,
            login=None,
            template_hash=None,
            runtype=None,
            args=None,
            ssh=False,
            jupyter=False,
            direct=False,
            jupyter_lab=False,
            jupyter_dir=None):
        del image, disk, env, price, label, onstart_cmd, login, template_hash
        empty_args = args in ('', [''], [])
        if runtype:
            if ssh or jupyter or direct:
                raise ValueError('Pass either runtype= or the '
                                 'ssh/jupyter/direct flags, not both.')
            resolved = runtype
        else:
            resolved = 'args' if (args or empty_args) else None
            jupyter = jupyter or bool(jupyter_dir or jupyter_lab)
            if jupyter:
                resolved = ('jupyter_direc ssh_direc ssh_proxy'
                            if direct else 'jupyter_proxy ssh_proxy')
            elif ssh:
                resolved = 'ssh_direc ssh_proxy' if direct else 'ssh_proxy'
        return self._record(id=id, runtype=runtype, resolved=resolved)


@pytest.mark.parametrize('kwargs,expected', [
    ({
        'ssh': True,
        'direct': True
    }, 'ssh_direc ssh_proxy'),
    ({
        'ssh': True
    }, 'ssh_proxy'),
    ({
        'jupyter_lab': True
    }, 'jupyter_proxy ssh_proxy'),
    ({
        'jupyter_dir': '/workspace'
    }, 'jupyter_proxy ssh_proxy'),
    ({
        'args': []
    }, 'args'),
    ({
        'args': ['python', 'serve.py']
    }, 'args'),
])
def test_user_selected_mode_is_left_alone(use_sdk, kwargs, expected):
    sdk = use_sdk(_Sdk1Modes)
    assert _launch(dict(kwargs)) == 456
    assert sdk.created['runtype'] is None
    assert sdk.created['resolved'] == expected


def test_false_mode_flags_still_get_ssh(use_sdk):
    sdk = use_sdk(_Sdk1Modes)
    _launch({'ssh': False, 'jupyter': False, 'direct': False})
    assert sdk.created['resolved'] == 'ssh'
