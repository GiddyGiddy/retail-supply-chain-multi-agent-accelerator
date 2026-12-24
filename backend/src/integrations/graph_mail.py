"""Read and send mail for the dedicated purchasing mailbox with Microsoft Graph.

An app registration with the Mail.Read and Mail.Send application permissions, limited in
Exchange Online to this one mailbox, signs in with a client secret. Mail is never deleted,
moved or marked.
"""

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from agents.external_context.http_settings import tls_verify
from agents.tools.business_central import TOKEN_URL

GRAPH_HOST = "https://graph.microsoft.com"
SCOPE = f"{GRAPH_HOST}/.default"
MAX_PAGES = 10
MAX_TEXT = 8000


class MailError(RuntimeError):
    """The mailbox could not be read or the message could not be sent."""


@dataclass(frozen=True)
class MailConfig:
    mailbox: str
    tenant_id: str
    client_id: str
    client_secret: str

    @classmethod
    def from_env(cls) -> "MailConfig":
        return cls(
            mailbox=os.getenv("PURCHASING_MAILBOX", "").strip(),
            tenant_id=os.getenv("GRAPH_TENANT_ID", "").strip() or os.getenv("BC_TENANT_ID", "").strip(),
            client_id=os.getenv("GRAPH_CLIENT_ID", "").strip(),
            client_secret=os.getenv("GRAPH_CLIENT_SECRET", ""),
        )

    def validate(self) -> None:
        if not all((self.mailbox, self.tenant_id, self.client_id, self.client_secret)):
            raise MailError("Set PURCHASING_MAILBOX, GRAPH_CLIENT_ID and GRAPH_CLIENT_SECRET")


@dataclass(frozen=True)
class InboundMessage:
    message_id: str
    sender: str
    subject: str
    # Only the new part of a reply: quoted earlier mail would repeat our own figures.
    text: str
    received_at: datetime


class GraphMailClient:
    def __init__(self, config: MailConfig, *, transport: httpx.BaseTransport | None = None) -> None:
        config.validate()
        self.config = config
        self._http = httpx.Client(transport=transport, timeout=30.0, follow_redirects=False, verify=tls_verify())

    def __enter__(self) -> "GraphMailClient":
        return self

    def __exit__(self, *args: object) -> None:
        self._http.close()

    def _headers(self) -> dict[str, str]:
        try:
            response = self._http.post(TOKEN_URL.format(tenant=self.config.tenant_id), data={
                "grant_type": "client_credentials", "client_id": self.config.client_id,
                "client_secret": self.config.client_secret, "scope": SCOPE,
            })
            response.raise_for_status()
            token = response.json()["access_token"]
        except (httpx.HTTPError, ValueError, KeyError) as error:
            raise MailError("Microsoft Graph sign-in failed") from error
        return {"Authorization": f"Bearer {token}", "Prefer": 'outlook.body-content-type="text"'}

    @property
    def _user(self) -> str:
        return f"{GRAPH_HOST}/v1.0/users/{quote(self.config.mailbox)}"

    def received_since(self, since: datetime) -> list[InboundMessage]:
        """Inbox messages received since then, oldest first. A very full inbox keeps the newest."""
        headers = self._headers()
        url: str | None = f"{self._user}/mailFolders/inbox/messages"
        params: dict[str, str] | None = {
            "$filter": f"receivedDateTime ge {since.astimezone(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
            "$orderby": "receivedDateTime desc",
            "$select": "internetMessageId,subject,from,receivedDateTime,uniqueBody,body",
            "$top": "25",
        }
        found = []
        for _ in range(MAX_PAGES):
            try:
                response = self._http.get(url, headers=headers, params=params)
                response.raise_for_status()
                body = response.json()
                found += [message for row in body["value"] if (message := _message(row))]
            except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as error:
                raise MailError("The purchasing mailbox could not be read") from error
            url, params = body.get("@odata.nextLink"), None
            if not url:
                break
            if urlsplit(url).netloc != urlsplit(GRAPH_HOST).netloc:
                raise MailError("Microsoft Graph returned an unsafe pagination link")
        return found[::-1]

    def send(self, to: str, subject: str, body: str) -> None:
        headers = self._headers()
        message = {
            "subject": subject, "body": {"contentType": "Text", "content": body},
            "toRecipients": [{"emailAddress": {"address": to}}],
        }
        try:
            response = self._http.post(
                f"{self._user}/sendMail", headers=headers, json={"message": message, "saveToSentItems": True},
            )
            response.raise_for_status()
        except httpx.HTTPError as error:
            raise MailError("The email could not be sent") from error


def _message(row: dict[str, Any]) -> InboundMessage | None:
    sender = ((row.get("from") or {}).get("emailAddress") or {}).get("address")
    if not row.get("internetMessageId") or not sender:
        return None
    text = (row.get("uniqueBody") or {}).get("content") or (row.get("body") or {}).get("content") or ""
    return InboundMessage(
        message_id=str(row["internetMessageId"])[:500], sender=str(sender).strip().lower(),
        subject=str(row.get("subject") or "")[:300], text=str(text)[:MAX_TEXT],
        received_at=datetime.fromisoformat(str(row["receivedDateTime"]).replace("Z", "+00:00")),
    )
