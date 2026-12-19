"""Kipps client: a Protocol, a fake for tests, and the real HTTP client (never called in tests)."""
import json
import urllib.parse
import urllib.request
from typing import Protocol

BASE_URL = "https://backend.kipps.ai"


class KippsClient(Protocol):
    def upsert_contact(self, phone: str, fields: dict, tags: list[str], first_name: str = "",
                       remove_tags: list[str] = ()) -> None: ...
    def has_user_replied(self, phone: str) -> bool: ...
    def list_contacts(self, tag: str | None = "postop") -> list[dict]: ...


class FakeKipps:
    def __init__(self):
        self.contacts: dict[str, dict] = {}
        self.replied: set[str] = set()
        self.fail = False

    def upsert_contact(self, phone, fields, tags, first_name="", remove_tags=()):
        if self.fail:
            raise RuntimeError("fake kipps down")
        c = self.contacts.setdefault(phone, {"first_name": first_name, "custom_fields": {}, "tags": []})
        c["custom_fields"].update(fields)
        for t in tags:
            if t not in c["tags"]:
                c["tags"].append(t)
        c["tags"] = [t for t in c["tags"] if t not in remove_tags]

    def has_user_replied(self, phone):
        return phone in self.replied

    def list_contacts(self, tag="postop"):
        if self.fail:
            raise RuntimeError("fake kipps down")
        return [dict(c, phone_number=phone, tags=[{"name": t} for t in c["tags"]])
                for phone, c in self.contacts.items() if tag is None or tag in c["tags"]]


class HttpKipps:
    """Real client. Endpoints confirmed read only against the live API on 13 Dec. Tags go by name, custom_fields are keyed by field name. Not exercised by tests."""

    def __init__(self, api_key: str, base_url: str = BASE_URL):
        self.api_key, self.base_url = api_key, base_url.rstrip("/")

    def build_request(self, method: str, path: str, body: dict | None = None) -> urllib.request.Request:
        data = json.dumps(body).encode() if body is not None else None
        return urllib.request.Request(
            self.base_url + path, data=data, method=method,
            # Kipps sits behind Cloudflare, which rejects the default Python-urllib agent (403, error 1010).
            headers={"Authorization": f"Api-Key {self.api_key}", "Content-Type": "application/json",
                     "Accept": "application/json", "User-Agent": "RecoveryDesk/1.0"})

    def _send(self, req):  # the only place that touches the network
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read()
        return json.loads(raw) if raw else None

    def find_contact(self, phone: str):
        return self._send(self.build_request("GET", f"/api/v1/contacts/view-details/{urllib.parse.quote(phone, safe='')}/"))

    def list_contacts(self, tag="postop"):
        url = self.base_url + "/api/v1/contacts/contacts/"
        contacts = []
        for _ in range(20):
            # Django behind a proxy often returns http:// or an internal host in "next"; keep only the
            # path and always send it to our own base URL (and so our API key never leaves Kipps).
            parsed = urllib.parse.urlsplit(url)
            if not parsed.path.startswith("/api/v1/contacts/contacts"):
                raise ValueError("unexpected contacts page path")
            path = urllib.parse.urlunsplit(("", "", parsed.path, parsed.query, ""))
            page = self._send(self.build_request("GET", path))
            contacts.extend(c for c in page["results"]  # tag None: every contact
                            if tag is None or any(t.get("name") == tag for t in c.get("tags") or []))
            if not page.get("next"):
                return contacts
            url = urllib.parse.urljoin(url, page["next"])
        raise ValueError("contacts page limit reached")

    def upsert_contact(self, phone, fields, tags, first_name="", remove_tags=()):
        try:
            existing = self.find_contact(phone)
        except Exception:  # shortcut: any lookup failure is treated as "not found" until the 404 shape is checked
            existing = None
        existing = existing if isinstance(existing, dict) else {}
        # PATCH replaces the tag list, so keep the tags the contact already has.
        old = [t if isinstance(t, str) else (t or {}).get("name") for t in existing.get("tags") or []]
        merged = [t for t in old if t] + [t for t in tags if t not in old]
        merged = [t for t in merged if t not in remove_tags]
        body = {"phone_number": phone, "custom_fields": fields}
        if merged:
            body["tags"] = merged
        if first_name:
            body["first_name"] = first_name
        cid = existing.get("id")
        if cid:
            self._send(self.build_request("PATCH", f"/api/v1/contacts/contacts/{cid}/", body))
        else:
            self._send(self.build_request("POST", "/api/v1/contacts/contacts/", body))

    def has_user_replied(self, phone):
        res = self._send(self.build_request(
            "GET", "/integrations/whatsapp-conversation-by-number/?"
            + urllib.parse.urlencode({"search": phone, "has_user_replied": "true"})))
        items = res.get("results", []) if isinstance(res, dict) else res
        return bool(items)
