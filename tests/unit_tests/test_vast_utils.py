from sky.provision.vast import utils


def test_build_offer_query_uses_country_and_preserves_gpu_filter():
    query = utils._build_offer_query(
        '1x-RTX_5060_Ti-2048',
        'Texas, US, NA',
        256,
        secure_only=False,
    )

    assert 'chunked=true' not in query
    assert 'georegion=true' not in query
    assert 'geolocation="US"' in query
    assert 'gpu_name="RTX 5060 Ti"' in query
    assert 'num_gpus=1' in query
    assert 'disk_space>=256' in query


def test_build_offer_query_supports_region_without_continent():
    query = utils._build_offer_query(
        '1x-RTX_4090-2048',
        'Tokyo, JP',
        100,
        secure_only=True,
    )

    assert 'geolocation="JP"' in query
    assert 'datacenter=true' in query
    assert 'hosting_type>=1' in query


def test_country_code_from_region_without_country():
    assert utils._country_code_from_region('NA') is None
