"""Which model service the agents call.

Azure OpenAI, signed in with Microsoft Entra ID, when AZURE_OPENAI_ENDPOINT is set; otherwise
OpenAI directly with OPENAI_API_KEY. The default models are reasoning models: they reject
`temperature`, and on Chat Completions accept function tools only with reasoning_effort "none".
"""

import os
from collections.abc import Callable
from functools import lru_cache

import httpx
from openai import OpenAI, OpenAIError

from agents.external_context.http_settings import tls_verify

# On Azure this is also the deployment name.
DEFAULT_MODEL = "gpt-6-luna"


def llm_configured() -> bool:
    return bool(os.getenv("AZURE_OPENAI_ENDPOINT") or os.getenv("OPENAI_API_KEY"))


# Model features that are on unless their variable is set to something other than "true".
ON_BY_DEFAULT = frozenset({
    "SUPPLIER_RISK_ENABLED", "SUPPLY_ADVICE_ENABLED", "EXTERNAL_CONTEXT_LLM_ENABLED",
    "SUPERVISOR_QUESTIONS_ENABLED",
})


def feature_on(flag: str) -> bool:
    return os.getenv(flag, "true" if flag in ON_BY_DEFAULT else "").strip().lower() == "true"


@lru_cache(maxsize=1)
def _entra_token() -> Callable[[], str]:
    from azure.core.exceptions import ClientAuthenticationError
    from azure.identity import DefaultAzureCredential, get_bearer_token_provider

    provider = get_bearer_token_provider(DefaultAzureCredential(), "https://ai.azure.com/.default")

    def token() -> str:
        try:
            return provider()
        except ClientAuthenticationError as error:
            # Callers handle OpenAIError; a failed sign-in is one more way a model call fails.
            raise OpenAIError("Could not sign in to Azure OpenAI") from error

    return token


def llm_client() -> OpenAI:
    endpoint = os.getenv("AZURE_OPENAI_ENDPOINT", "").rstrip("/")
    service = (
        {"base_url": f"{endpoint}/openai/v1/", "api_key": _entra_token()}
        if endpoint
        else {"api_key": os.environ["OPENAI_API_KEY"]}
    )
    return OpenAI(**service, timeout=60, max_retries=1, http_client=httpx.Client(verify=tls_verify()))
