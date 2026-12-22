import os
from dataclasses import dataclass
from uuid import UUID

import httpx

from agents.external_context.http_settings import tls_verify
from agents.tools.business_central import API_HOST, SCOPE, TOKEN_URL, BusinessCentralConfig

EXPECTED_TENANT_ID = "a06a9946-783a-4818-b772-9d85ac1827a9"
EXPECTED_ENVIRONMENT = "InventarMind_BC"
EXPECTED_COMPANY_ID = "72839efa-33d7-f111-9260-e4fade46006f"
ADMIN_ENVIRONMENT_URL = (
    f"{API_HOST}/admin/v2.29/applications/BusinessCentral/environments/{EXPECTED_ENVIRONMENT}"
)


class SandboxVerificationError(RuntimeError):
    """A sandbox target could not be verified safely."""


@dataclass(frozen=True)
class SandboxVerifierCredentials:
    client_id: str
    client_secret: str

    @classmethod
    def from_env(cls) -> "SandboxVerifierCredentials":
        return cls(
            client_id=os.getenv("BC_SANDBOX_VERIFIER_CLIENT_ID", ""),
            client_secret=os.getenv("BC_SANDBOX_VERIFIER_CLIENT_SECRET", ""),
        )


def _uuid_matches(value: object, expected: str) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return UUID(value) == UUID(expected)
    except ValueError:
        return False


def matches_sandbox_target(tenant_id: str, environment: str, company_id: str) -> bool:
    return (
        _uuid_matches(tenant_id, EXPECTED_TENANT_ID)
        and environment == EXPECTED_ENVIRONMENT
        and _uuid_matches(company_id, EXPECTED_COMPANY_ID)
    )


def verify_sandbox_target(
    config: BusinessCentralConfig,
    credentials: SandboxVerifierCredentials,
    *,
    transport: httpx.BaseTransport | None = None,
) -> None:
    if not matches_sandbox_target(config.tenant_id, config.environment, config.company_id):
        raise SandboxVerificationError("Configured Business Central target does not match the approved sandbox target")
    if (
        not credentials.client_id
        or not credentials.client_secret
        or not _uuid_matches(credentials.client_id, credentials.client_id)
        or not _uuid_matches(config.client_id, config.client_id)
        or _uuid_matches(credentials.client_id, config.client_id)
    ):
        raise SandboxVerificationError("A separate sandbox verifier identity and Business Central client ID are required")

    try:
        with httpx.Client(transport=transport, timeout=15.0, follow_redirects=False, verify=tls_verify()) as client:
            response = client.post(
                TOKEN_URL.format(tenant=EXPECTED_TENANT_ID),
                data={
                    "grant_type": "client_credentials",
                    "client_id": credentials.client_id,
                    "client_secret": credentials.client_secret,
                    "scope": SCOPE,
                },
            )
            response.raise_for_status()
            token_body = response.json()
            token = token_body.get("access_token") if isinstance(token_body, dict) else None
            if not isinstance(token, str) or not token:
                raise SandboxVerificationError("Sandbox verifier did not receive an access token")
            response = client.get(ADMIN_ENVIRONMENT_URL, headers={"Authorization": f"Bearer {token}"})
            response.raise_for_status()
            body = response.json()
    except ImportError as error:
        raise SandboxVerificationError(
            "EXTERNAL_CONTEXT_SYSTEM_CA_STORE is set but the truststore package is not installed"
        ) from error
    except (httpx.HTTPError, ValueError) as error:
        raise SandboxVerificationError("Could not verify the environment with Business Central Admin Center") from error

    if not isinstance(body, dict):
        raise SandboxVerificationError("Business Central Admin Center returned an unexpected environment response")
    if "value" in body:
        environments = body["value"]
        if not isinstance(environments, list) or len(environments) != 1 or not isinstance(environments[0], dict):
            raise SandboxVerificationError("Business Central Admin Center returned an unexpected environment response")
        environment = environments[0]
    else:
        environment = body
    if (
        environment.get("name") != EXPECTED_ENVIRONMENT
        or environment.get("applicationFamily") != "BusinessCentral"
        or not _uuid_matches(environment.get("aadTenantId"), EXPECTED_TENANT_ID)
        or environment.get("type") != "Sandbox"
        or environment.get("status") != "Active"
    ):
        raise SandboxVerificationError("Business Central did not confirm the expected active sandbox environment")
