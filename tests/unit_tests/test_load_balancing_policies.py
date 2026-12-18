from starlette.requests import Request

from sky.serve import load_balancing_policies


def test_request_repr_redacts_sensitive_fields():
    request = Request({
        'type': 'http',
        'method': 'GET',
        'path': '/v1/generate',
        'query_string': (b'prompt=hello&api_key=query-secret&empty='),
        'headers': [
            (b'authorization', b'Bearer header-secret'),
            (b'x-custom', b'custom-secret'),
            (b'x-empty', b''),
            (b'x-request-id', b'example-id-123'),
        ],
        'scheme': 'https',
        'server': ('localhost', 443),
        'client': ('127.0.0.1', 1234),
        'root_path': '',
        'http_version': '1.1',
    })

    result = load_balancing_policies._request_repr(request)

    assert result == (
        '<Request method="GET" url="/v1/generate" '
        "headers={'authorization': '<redacted>', 'x-custom': '<redacted>', "
        "'x-empty': '', 'x-request-id': '<redacted>'} "
        "query_params={'prompt': '<redacted>', 'api_key': '<redacted>', "
        "'empty': ''}>")
