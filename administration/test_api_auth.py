from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase
from django.urls import URLResolver, get_resolver
from rest_framework.test import APIRequestFactory


def routes(patterns):
    for route in patterns:
        if isinstance(route, URLResolver):
            yield from routes(route.url_patterns)
        else:
            yield route


class ApiAuthenticationTests(SimpleTestCase):
    def test_all_api_views_require_login(self):
        factory = APIRequestFactory()
        checked = 0
        for group in get_resolver().url_patterns:
            if not str(group.pattern).lstrip("^").startswith("api/"):
                continue
            for route in routes([group]):
                if route.name == "UserLogin":
                    continue
                with self.subTest(route=route.name):
                    response = route.callback(factory.get("/api/v1/"))
                    self.assertEqual(response.status_code, 401)
                    checked += 1
        self.assertGreater(checked, 0)

    def test_invalid_token_and_anonymous_writes(self):
        for method in ("get", "post", "put", "patch", "delete", "options"):
            with self.subTest(method=method):
                self.assertEqual(getattr(self.client, method)("/api/v1/products/").status_code, 401)
        response = self.client.get("/api/v1/users/", HTTP_X_AUTH_TOKEN="invalid")
        self.assertEqual(response.status_code, 401)

    @patch("administration.models.User.objects.filter")
    def test_login_token_grants_access(self, users):
        user = SimpleNamespace(id=1, email="test@example.org", name="Test", userRole="user",
                               company_id=2, company=SimpleNamespace(id=2))
        users.return_value.count.return_value = 1
        users.return_value.__getitem__.return_value = user
        users.return_value.first.return_value = user
        login = "/api/v1/auth/login/"
        self.assertEqual(self.client.get(login).status_code, 405)
        response = self.client.post(login, {"email": user.email, "password": "test"},
                                    content_type="application/json")
        token = response.json()["apiToken"]
        response = self.client.get("/api/v1/", HTTP_X_AUTH_TOKEN=token)
        self.assertEqual(response.status_code, 200)
        users.assert_called_with(pk=1, company_id=2)
