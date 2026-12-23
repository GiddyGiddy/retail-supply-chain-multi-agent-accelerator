import httpx
import pytest
from azure.core.exceptions import ClientAuthenticationError
from openai import OpenAIError

from agents import llm


@pytest.fixture(autouse=True)
def _fresh_token_provider(monkeypatch):
    monkeypatch.delenv("AZURE_OPENAI_ENDPOINT", raising=False)
    llm._entra_token.cache_clear()
    yield
    llm._entra_token.cache_clear()


def test_azure_endpoint_is_used_with_an_entra_token_instead_of_the_openai_key(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.openai.azure.com/")
    monkeypatch.setenv("OPENAI_API_KEY", "unused-key")
    monkeypatch.setattr("azure.identity.get_bearer_token_provider", lambda *_: lambda: "entra-token")
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"object": "list", "data": []})

    class MockedClient(httpx.Client):
        def __init__(self, **_):
            super().__init__(transport=httpx.MockTransport(handle))

    monkeypatch.setattr(llm.httpx, "Client", MockedClient)

    llm.llm_client().models.list()

    assert str(requests[0].url) == "https://example.openai.azure.com/openai/v1/models"
    assert requests[0].headers["authorization"] == "Bearer entra-token"


def test_failed_azure_sign_in_is_reported_as_a_model_error(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.openai.azure.com")

    def refuse():
        raise ClientAuthenticationError("no identity")

    monkeypatch.setattr("azure.identity.get_bearer_token_provider", lambda *_: refuse)

    with pytest.raises(OpenAIError):
        llm._entra_token()()
