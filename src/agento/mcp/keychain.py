"""Secret storage abstraction using macOS Keychain via /usr/bin/security (C2)."""

from __future__ import annotations

import asyncio
from typing import Protocol


class SecretStore(Protocol):
    """Protocol for storing AgentO-managed connector credentials outside SQLite/logs."""

    async def set_secret(self, service: str, account: str, secret: str) -> None: ...

    async def get_secret(self, service: str, account: str) -> str | None: ...

    async def delete_secret(self, service: str, account: str) -> None: ...


class MacOSKeychainSecretStore:
    """macOS Keychain adapter backed by `/usr/bin/security` (zero third-party native deps)."""

    SECURITY_BIN = "/usr/bin/security"

    async def set_secret(self, service: str, account: str, secret: str) -> None:
        proc = await asyncio.create_subprocess_exec(
            self.SECURITY_BIN,
            "add-generic-password",
            "-U",
            "-s",
            service,
            "-a",
            account,
            "-w",
            secret,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(
                f"Failed to store Keychain secret for {service}/{account}: "
                f"{stderr.decode('utf-8', errors='replace').strip()}"
            )

    async def get_secret(self, service: str, account: str) -> str | None:
        proc = await asyncio.create_subprocess_exec(
            self.SECURITY_BIN,
            "find-generic-password",
            "-s",
            service,
            "-a",
            account,
            "-w",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        if proc.returncode != 0:
            return None
        return stdout.decode("utf-8").strip()

    async def delete_secret(self, service: str, account: str) -> None:
        proc = await asyncio.create_subprocess_exec(
            self.SECURITY_BIN,
            "delete-generic-password",
            "-s",
            service,
            "-a",
            account,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await proc.communicate()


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
