"""Your AI connections and their API keys.

* A connection is a name you choose plus a request format, endpoint, model and the local-endpoint switch.
  You can keep several (for example "Azure GPT", "Azure Grok", "Gemini") and pick one per document.
  Connections are not secret. They are kept in %LOCALAPPDATA%\\plsql-translator\\ai_settings.json, never
  in results, workspaces or documents.
* Each connection's API key is secret. In order of preference it comes from:
    1. Windows Credential Manager ("Remember on this computer"), encrypted under the Windows account,
       one entry per connection;
    2. this session only (kept in memory, forgotten on Quit);
    3. for the connection made from the BYO_AI_* environment variables only: BYO_AI_API_KEY.
  A key is never written to a file, a log, a document, a page or the browser, and one connection's key
  is never sent to another connection's endpoint.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

CREDENTIAL_TARGET = "plsql-translator/ai-api-key"
STYLES = {"openai": "OpenAI-compatible (chat completions)", "anthropic": "Anthropic Messages"}
DEFAULT_ENDPOINTS = {"openai": "https://api.openai.com/v1", "anthropic": "https://api.anthropic.com"}
ENV_ID = "env"


@dataclass(slots=True)
class AiSettings:
    """One connection."""
    style: str = "openai"
    endpoint: str = ""
    model: str = ""
    allow_local_http: bool = False
    id: str = "default"
    name: str = "My AI"
    time_limit_s: int = 180       # the longest one document waits for this service, retries included

    def configured(self) -> bool:
        return self.style in STYLES and bool(self.endpoint) and bool(self.model)


def settings_path() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "plsql-translator" / "ai_settings.json"


def _profile(data: dict) -> AiSettings:
    return AiSettings(**{k: v for k, v in data.items() if k in AiSettings.__slots__})


def load_profiles() -> list[AiSettings]:
    """Saved connections; with none saved, one made from the BYO_AI_* environment variables (if set)."""
    try:
        data = json.loads(settings_path().read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("profiles"), list):
            return [_profile(p) for p in data["profiles"] if isinstance(p, dict)]
        if isinstance(data, dict) and "endpoint" in data:            # the older single-connection file
            return [_profile(data)]
    except (OSError, ValueError, TypeError):
        pass
    endpoint, model = os.environ.get("BYO_AI_BASE_URL", "").strip(), os.environ.get("BYO_AI_MODEL", "").strip()
    if endpoint and model:
        style = os.environ.get("BYO_AI_PROVIDER", "").strip().lower()
        return [AiSettings(style=style if style in STYLES else "openai", endpoint=endpoint, model=model,
                           id=ENV_ID, name="From environment variables")]
    return []


def save_profiles(profiles: list[AiSettings]) -> None:
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"profiles": [asdict(p) for p in profiles if p.id != ENV_ID]}, indent=1),
                   encoding="utf-8")
    os.replace(tmp, path)


def find_profile(profile_id: str) -> AiSettings | None:
    return next((p for p in load_profiles() if p.id == profile_id), None)


def new_profile_id(name: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:24] or "connection"
    while True:
        pid = f"{base}-{secrets.token_hex(2)}"
        if pid not in taken and pid != ENV_ID:
            return pid


# ------------------------------------------------------------------ the keys


def credential_target(profile_id: str) -> str:
    return CREDENTIAL_TARGET if profile_id == "default" else f"{CREDENTIAL_TARGET}/{profile_id}"


class KeyStore:
    """Where each connection's key lives for this run. `vault` is Windows Credential Manager (or a fake in tests)."""

    def __init__(self, vault=None):
        self.vault = vault if vault is not None else WindowsVault()
        self._session: dict[str, str] = {}

    def set(self, profile_id: str, key: str, remember: bool) -> str:
        """Returns where it was kept: 'saved' or 'session'."""
        key = key.strip()
        if not key:
            raise ValueError("the key is empty")
        if remember and self.vault.available():
            self.vault.write(credential_target(profile_id), key)
            self._session.pop(profile_id, None)
            return "saved"
        self._session[profile_id] = key
        return "session"

    def delete(self, profile_id: str) -> None:
        self._session.pop(profile_id, None)
        if self.vault.available():
            self.vault.delete(credential_target(profile_id))

    def get(self, profile_id: str) -> str | None:
        if self._session.get(profile_id):
            return self._session[profile_id]
        if self.vault.available():
            saved = self.vault.read(credential_target(profile_id))
            if saved:
                return saved
        if profile_id == ENV_ID:
            return os.environ.get("BYO_AI_API_KEY") or None
        return None

    def source(self, profile_id: str) -> str | None:
        """'session' | 'saved' | 'environment' | None: shown to the user instead of the key."""
        if self._session.get(profile_id):
            return "session"
        if self.vault.available() and self.vault.read(credential_target(profile_id)):
            return "saved"
        if profile_id == ENV_ID and os.environ.get("BYO_AI_API_KEY"):
            return "environment"
        return None


class WindowsVault:
    """Windows Credential Manager through the Win32 API (advapi32 CredWriteW/CredReadW/CredDeleteW)."""

    def available(self) -> bool:
        return os.name == "nt"

    @staticmethod
    def _api():
        import ctypes
        from ctypes import wintypes

        class CREDENTIALW(ctypes.Structure):
            _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                        ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME),
                        ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_char)),
                        ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
                        ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
                        ("UserName", wintypes.LPWSTR)]

        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        advapi.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIALW), wintypes.DWORD]
        advapi.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                     ctypes.POINTER(ctypes.POINTER(CREDENTIALW))]
        advapi.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        advapi.CredFree.argtypes = [ctypes.c_void_p]
        return ctypes, CREDENTIALW, advapi

    CRED_TYPE_GENERIC = 1
    CRED_PERSIST_LOCAL_MACHINE = 2

    def write(self, target: str, secret: str) -> None:
        ctypes, CREDENTIALW, advapi = self._api()
        blob = secret.encode("utf-16-le")
        buf = ctypes.create_string_buffer(blob, len(blob))
        cred = CREDENTIALW(Type=self.CRED_TYPE_GENERIC, TargetName=target, Persist=self.CRED_PERSIST_LOCAL_MACHINE,
                           CredentialBlobSize=len(blob), CredentialBlob=ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)),
                           UserName="plsql-translator")
        if not advapi.CredWriteW(ctypes.byref(cred), 0):
            raise OSError(ctypes.get_last_error(), "Windows Credential Manager refused to save the key")

    def read(self, target: str) -> str | None:
        ctypes, CREDENTIALW, advapi = self._api()
        ptr = ctypes.POINTER(CREDENTIALW)()
        if not advapi.CredReadW(target, self.CRED_TYPE_GENERIC, 0, ctypes.byref(ptr)):
            return None
        try:
            cred = ptr.contents
            return ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize).decode("utf-16-le")
        finally:
            advapi.CredFree(ptr)

    def delete(self, target: str) -> None:
        ctypes, _, advapi = self._api()
        advapi.CredDeleteW(target, self.CRED_TYPE_GENERIC, 0)      # missing is fine
