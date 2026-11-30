from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from ecf.dgii_auth import DGIIAuthenticator, DGIIAuthenticationError


@pytest.mark.parametrize('error,expected', [
    (requests.exceptions.ReadTimeout(), 'tiempo de espera (6 segundos)'),
    (requests.exceptions.SSLError(), 'HTTPS/TLS'),
    (requests.exceptions.ConnectionError(), 'DNS'),
])
@pytest.mark.parametrize('operation', ['seed', 'validation'])
def test_auth_network_error_explains_cause(error, expected, operation):
    session = Mock()
    session.get.side_effect = error
    session.post.side_effect = error
    client = DGIIAuthenticator(SimpleNamespace(auth_base_url='https://example.test/auth', request_timeout_seconds=6), None, session)
    with pytest.raises(DGIIAuthenticationError, match=expected.replace('(', r'\(').replace(')', r'\)')):
        if operation == 'seed':
            client.get_seed()
        else:
            client.validate_seed(b'<seed/>')
    assert session.get.call_count + session.post.call_count == 1
