"""Secret storage abstraction using macOS Keychain via /usr/bin/security (C2)."""

from __future__ import annotations

import asyncio
import re
from typing import Protocol

from agento.domain.errors import SecretStoreError

# `security -i` reads commands in lines of about 4 KB and the secret is hex-encoded (2x)
MAX_SECRET_LENGTH = 1500
_SAFE_NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}")


class SecretStore(Protocol):
    """Protocol for storing AgentO-managed connector credentials outside SQLite/logs."""

    async def set_secret(self, service: str, account: str, secret: str) -> None: ...

    async def get_secret(self, service: str, account: str) -> str | None: ...

    async def delete_secret(self, service: str, account: str) -> None: ...


class MacOSKeychainSecretStore:
    """macOS Keychain adapter backed by `/usr/bin/security` (zero third-party native deps)."""

    SECURITY_BIN = "/usr/bin/security"

    def __init__(self, *, keychain_path: str | None = None) -> None:
        # None uses the user's default keychain; tests pass a temporary one
        self._keychain_args = [keychain_path] if keychain_path is not None else []

    async def _run(self, *args: str, stdin: str | None = None) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(
            self.SECURITY_BIN,
            *args,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate(stdin.encode("ascii") if stdin is not None else None)
        return proc.returncode or 0, stdout.decode("utf-8", errors="replace")

    async def set_secret(self, service: str, account: str, secret: str) -> None:
        """Store a secret without ever placing it in a process argument list.

        The command goes to `security -i` over stdin. That mode splits long lines into separate
        commands and exits 0 on failure, so length is bounded and the write is read back.
        Errors never include tool output, which can echo parts of the command.
        """
        value = secret.strip()
        if not value or not value.isascii() or not value.isprintable():
            raise SecretStoreError("Connector secret must be non-empty printable ASCII text.")
        if len(value) > MAX_SECRET_LENGTH:
            raise SecretStoreError(
                f"Connector secret is too long ({len(value)} > {MAX_SECRET_LENGTH} characters)."
            )
        for name in (service, account):
            if not _SAFE_NAME_RE.fullmatch(name):
                raise SecretStoreError(f"Unsupported Keychain item name: {name!r}")

        keychain = "".join(f' "{path}"' for path in self._keychain_args)
        await self._run(
            "-i",
            stdin=(
                f"add-generic-password -U -s {service} -a {account} "
                f"-X {value.encode('ascii').hex()}{keychain}\n"
            ),
        )
        if await self.get_secret(service, account) != value:
            raise SecretStoreError(f"Failed to store Keychain secret for {service}/{account}.")

    async def get_secret(self, service: str, account: str) -> str | None:
        returncode, stdout = await self._run(
            "find-generic-password", "-s", service, "-a", account, "-w", *self._keychain_args
        )
        return stdout.strip() if returncode == 0 else None

    async def delete_secret(self, service: str, account: str) -> None:
        await self._run(
            "delete-generic-password", "-s", service, "-a", account, *self._keychain_args
        )


class InMemorySecretStore:
    """In-memory SecretStore for isolated tests without touching the host Keychain."""

    def __init__(self) -> None:
        self._items: dict[tuple[str, str], str] = {}

    async def set_secret(self, service: str, account: str, secret: str) -> None:
        self._items[(service, account)] = secret

    async def get_secret(self, service: str, account: str) -> str | None:
        return self._items.get((service, account))

    async def delete_secret(self, service: str, account: str) -> None:
        self._items.pop((service, account), None)
