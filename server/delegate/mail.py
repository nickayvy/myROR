"""Mail access for delegated tasks: find a contact, search recent mail, create / send /
delete a draft. `GmailProvider` talks to the Gmail and People REST APIs with an OAuth
token from `python -m delegate.google_auth`; `FakeMail` is for tests.

What the model can reach is deliberately small: contact names and addresses, and for
mail only sender, subject, date and Gmail's ~200-character snippet. It never sees full
message bodies, and it has no send tool: `send_draft` is called only by the approve route.
"""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Protocol

import httpx

GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
PEOPLE = "https://people.googleapis.com/v1"
TOKEN_URL = "https://oauth2.googleapis.com/token"

# Requested by google_auth.py. gmail.compose covers creating, sending and deleting drafts.
SCOPES = (
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/contacts.readonly",
    "https://www.googleapis.com/auth/contacts.other.readonly",
    "https://www.googleapis.com/auth/directory.readonly",
)


class MailError(RuntimeError):
    pass


class MailNotConfigured(MailError):
    pass


@dataclass
class Contact:
    name: str
    email: str


@dataclass
class MailHit:
    thread_id: str
    message_id_header: str  # RFC 822 Message-ID, for In-Reply-To
    sender: str
    subject: str
    date: str
    snippet: str


@dataclass
class Draft:
    draft_id: str
    to: str
    subject: str
    body: str
    thread_id: str = ""


class MailProvider(Protocol):
    async def find_contacts(self, name: str) -> list[Contact]: ...
    async def search(self, query: str) -> list[MailHit]: ...
    async def create_draft(self, *, to: str, subject: str, body: str,
                           reply_to: MailHit | None) -> Draft: ...
    async def send_draft(self, draft_id: str) -> str: ...
    async def delete_draft(self, draft_id: str) -> None: ...


def _addr(person: dict[str, Any]) -> Contact | None:
    emails = person.get("emailAddresses") or []
    if not emails:
        return None
    names = person.get("names") or [{}]
    return Contact(name=names[0].get("displayName", ""), email=emails[0].get("value", ""))


class GmailProvider:
    """Token file (written by google_auth.py, mode 0600):
    {"client_id", "client_secret", "refresh_token", "access_token", "expires_at"}."""

    def __init__(self, token_path: Path, client: httpx.AsyncClient | None = None) -> None:
        self.token_path = token_path
        self._client = client or httpx.AsyncClient(timeout=20.0)

    # ---- auth ----
    def _load(self) -> dict[str, Any]:
        try:
            return json.loads(self.token_path.read_text())
        except FileNotFoundError:
            raise MailNotConfigured(
                f"no Google token at {self.token_path}; run python -m delegate.google_auth"
            ) from None

    async def _token(self) -> str:
        tok = self._load()
        if tok.get("access_token") and tok.get("expires_at", 0) > time.time() + 60:
            return tok["access_token"]
        r = await self._client.post(TOKEN_URL, data={
            "client_id": tok["client_id"], "client_secret": tok["client_secret"],
            "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"})
        if r.status_code != 200:
            # invalid_grant: revoked, or expired (Testing-mode apps: 7 days). Re-run auth.
            raise MailNotConfigured(f"Google token refresh failed: {r.text[:200]}")
        data = r.json()
        tok["access_token"] = data["access_token"]
        tok["expires_at"] = time.time() + int(data.get("expires_in", 3600))
        tmp = self.token_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(tok))
        tmp.chmod(0o600)
        tmp.replace(self.token_path)
        return tok["access_token"]

    async def _call(self, method: str, url: str, **kw: Any) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {await self._token()}"}
        try:
            r = await self._client.request(method, url, headers=headers, **kw)
        except httpx.HTTPError as e:
            raise MailError(f"Google unreachable: {e}") from e
        if r.status_code >= 400:
            raise MailError(f"Google {r.status_code} on {url.split('/v1')[-1]}: {r.text[:200]}")
        return r.json() if r.content else {}

    # ---- contacts ----
    async def find_contacts(self, name: str) -> list[Contact]:
        out: list[Contact] = []
        searches = (
            ("GET", f"{PEOPLE}/people:searchContacts",
             {"query": name, "readMask": "names,emailAddresses", "pageSize": 5}),
            ("GET", f"{PEOPLE}/otherContacts:search",
             {"query": name, "readMask": "names,emailAddresses", "pageSize": 5}),
            ("GET", f"{PEOPLE}/people:searchDirectoryPeople",
             {"query": name, "readMask": "names,emailAddresses", "pageSize": 5,
              "sources": "DIRECTORY_SOURCE_TYPE_DOMAIN_PROFILE"}),
        )
        for method, url, params in searches:
            try:
                data = await self._call(method, url, params=params)
            except MailError:
                continue  # e.g. directory search off for this school; other sources still help
            for item in data.get("results", []) + data.get("people", []):
                c = _addr(item.get("person", item))
                if c and all(c.email.lower() != o.email.lower() for o in out):
                    out.append(c)
        return out[:8]

    # ---- mail ----
    async def search(self, query: str) -> list[MailHit]:
        data = await self._call("GET", f"{GMAIL}/messages",
                                params={"q": f"{query} newer_than:90d", "maxResults": 5})
        hits = []
        for m in data.get("messages", []):
            msg = await self._call("GET", f"{GMAIL}/messages/{m['id']}", params={
                "format": "metadata",
                "metadataHeaders": ["From", "Subject", "Date", "Message-ID"]})
            h = {x["name"].lower(): x["value"] for x in msg.get("payload", {}).get("headers", [])}
            hits.append(MailHit(thread_id=msg["threadId"],
                                message_id_header=h.get("message-id", ""),
                                sender=h.get("from", ""), subject=h.get("subject", ""),
                                date=h.get("date", ""), snippet=msg.get("snippet", "")))
        return hits

    async def create_draft(self, *, to: str, subject: str, body: str,
                           reply_to: MailHit | None) -> Draft:
        msg = EmailMessage()
        msg["To"] = to
        msg["Subject"] = subject
        if reply_to and reply_to.message_id_header:
            msg["In-Reply-To"] = reply_to.message_id_header
            msg["References"] = reply_to.message_id_header
        msg.set_content(body)
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        payload: dict[str, Any] = {"message": {"raw": raw}}
        if reply_to:
            payload["message"]["threadId"] = reply_to.thread_id
        data = await self._call("POST", f"{GMAIL}/drafts", json=payload)
        return Draft(draft_id=data["id"], to=to, subject=subject, body=body,
                     thread_id=reply_to.thread_id if reply_to else "")

    async def send_draft(self, draft_id: str) -> str:
        data = await self._call("POST", f"{GMAIL}/drafts/send", json={"id": draft_id})
        return data.get("id", "")

    async def delete_draft(self, draft_id: str) -> None:
        await self._call("DELETE", f"{GMAIL}/drafts/{draft_id}")


@dataclass
class FakeMail:
    contacts: list[Contact] = field(default_factory=list)
    hits: list[MailHit] = field(default_factory=list)
    drafts: dict[str, Draft] = field(default_factory=dict)
    sent: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    calls: list[tuple[str, Any]] = field(default_factory=list)

    async def find_contacts(self, name: str) -> list[Contact]:
        self.calls.append(("find_contacts", name))
        n = name.lower()
        return [c for c in self.contacts if n in c.name.lower() or n in c.email.lower()]

    async def search(self, query: str) -> list[MailHit]:
        self.calls.append(("search", query))
        words = query.lower().split()
        return [h for h in self.hits
                if any(w in (h.subject + h.snippet + h.sender).lower() for w in words)]

    async def create_draft(self, *, to: str, subject: str, body: str,
                           reply_to: MailHit | None) -> Draft:
        d = Draft(draft_id=f"d{len(self.drafts) + 1}", to=to, subject=subject, body=body,
                  thread_id=reply_to.thread_id if reply_to else "")
        self.drafts[d.draft_id] = d
        return d

    async def send_draft(self, draft_id: str) -> str:
        if draft_id not in self.drafts:
            raise MailError("no such draft")
        self.sent.append(draft_id)
        return f"m-{draft_id}"

    async def delete_draft(self, draft_id: str) -> None:
        self.deleted.append(draft_id)
        self.drafts.pop(draft_id, None)
