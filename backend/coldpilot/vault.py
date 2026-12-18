"""Encrypted secrets vault: Argon2id + AES-256-GCM, stored inside the root.

The vault file can be moved to another PC/drive and unlocked with the passphrase.
An optional "remember on this PC" wraps the random vault key with Windows DPAPI
(only the wrapped key is stored, still inside the root — never Credential Manager).
"""
from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path
from typing import Any

from argon2.low_level import Type, hash_secret_raw
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .config import get_paths
from .util import read_json, utcnow, write_json

AAD = b"coldpilot-vault-v1"
VAULT_CHECK = "coldpilot-vault-ok"
KDF_PARAMS = {"time_cost": 3, "memory_cost": 65536, "parallelism": 4, "hash_len": 32}


class VaultError(Exception):
    pass


class VaultLocked(VaultError):
    pass


class Vault:
    def __init__(self) -> None:
        self._key: bytes | None = None
        self._secrets: dict[str, Any] | None = None

    # ---- paths -------------------------------------------------------
    @property
    def vault_path(self) -> Path:
        return get_paths().vault_path

    @property
    def dpapi_path(self) -> Path:
        return get_paths().vault_key_path

    # ---- state -------------------------------------------------------
    def exists(self) -> bool:
        return self.vault_path.exists()

    @property
    def unlocked(self) -> bool:
        return self._key is not None and self._secrets is not None

    def meta(self) -> dict[str, Any]:
        data = read_json(self.vault_path, {}) or {}
        return {
            "exists": bool(data),
            "unlocked": self.unlocked,
            "kdf": data.get("kdf"),
            "params": data.get("params"),
            "created_at": data.get("created_at"),
            "updated_at": data.get("updated_at"),
            "remembered": self.dpapi_path.exists(),
            "secret_names": sorted((self._secrets or {}).keys()) if self.unlocked else [],
        }

    # ---- crypto ------------------------------------------------------
    def _derive(self, passphrase: str, salt: bytes, params: dict[str, int]) -> bytes:
        return hash_secret_raw(
            secret=passphrase.encode("utf-8"), salt=salt,
            time_cost=params["time_cost"], memory_cost=params["memory_cost"],
            parallelism=params["parallelism"], hash_len=params["hash_len"], type=Type.ID,
        )

    def _encrypt(self, secrets: dict[str, Any], key: bytes) -> dict[str, str]:
        nonce = os.urandom(12)
        payload = json.dumps({"check": VAULT_CHECK, "secrets": secrets}, ensure_ascii=False).encode("utf-8")
        ct = AESGCM(key).encrypt(nonce, payload, AAD)
        return {"nonce": base64.b64encode(nonce).decode(), "ciphertext": base64.b64encode(ct).decode()}

    def _write_vault(self, secrets: dict[str, Any], key: bytes, salt: bytes, params: dict[str, int], created_at: str | None = None) -> None:
        blob = self._encrypt(secrets, key)
        doc = {
            "version": 1, "kdf": "argon2id", "params": params, "salt": base64.b64encode(salt).decode(),
            **blob, "created_at": created_at or utcnow(), "updated_at": utcnow(),
        }
        write_json(self.vault_path, doc)

    def initialize(self, passphrase: str) -> None:
        """Create a brand-new vault. Fails if one already exists."""
        if self.exists():
            raise VaultError("Vault already exists; unlock it instead")
        if len(passphrase) < 8:
            raise VaultError("Passphrase must be at least 8 characters")
        salt = os.urandom(16)
        key = self._derive(passphrase, salt, KDF_PARAMS)
        self._write_vault({}, key, salt, KDF_PARAMS)
        self._key = key
        self._secrets = {}
        # Keep the freshly created vault unlocked so onboarding can store secrets immediately.

    def unlock(self, passphrase: str) -> None:
        data = read_json(self.vault_path, None)
        if not data:
            raise VaultError("No vault exists yet. Create a passphrase first.")
        try:
            salt = base64.b64decode(data["salt"])
            key = self._derive(passphrase, salt, data["params"])
            plaintext = AESGCM(key).decrypt(
                base64.b64decode(data["nonce"]), base64.b64decode(data["ciphertext"]), AAD
            )
            doc = json.loads(plaintext.decode("utf-8"))
        except (InvalidTag, KeyError, ValueError) as exc:
            raise VaultError("Wrong passphrase or corrupted vault") from exc
        if doc.get("check") != VAULT_CHECK:
            raise VaultError("Vault integrity check failed")
        self._key = key
        self._secrets = doc.get("secrets", {})

    def lock(self) -> None:
        self._key = None
        self._secrets = None

    def change_passphrase(self, old: str, new: str) -> None:
        if len(new) < 8:
            raise VaultError("Passphrase must be at least 8 characters")
        self.unlock(old)
        secrets = dict(self._secrets or {})
        salt = os.urandom(16)
        key = self._derive(new, salt, KDF_PARAMS)
        self._write_vault(secrets, key, salt, KDF_PARAMS)
        # A remembered key encrypted under the old key is no longer valid.
        self.forget_on_this_pc()
        self._key = key
        self._secrets = secrets

    # ---- persistence helpers ----------------------------------------
    def _save(self) -> None:
        if not self.unlocked:
            raise VaultLocked("Vault is locked")
        data = read_json(self.vault_path, {}) or {}
        salt = base64.b64decode(data["salt"])
        self._write_vault(self._secrets or {}, self._key or b"", salt, data["params"], data.get("created_at"))

    def _require(self) -> dict[str, Any]:
        if not self.unlocked:
            raise VaultLocked("Vault is locked; enter your passphrase to unlock secrets")
        assert self._secrets is not None
        return self._secrets

    # ---- secrets API -------------------------------------------------
    def set(self, name: str, value: Any) -> None:
        s = self._require()
        s[name] = value
        self._save()

    def get(self, name: str, default: Any = None) -> Any:
        return self._require().get(name, default)

    def delete(self, name: str) -> bool:
        s = self._require()
        existed = name in s
        s.pop(name, None)
        self._save()
        return existed

    def keys(self) -> list[str]:
        return sorted(self._require().keys())

    def items(self) -> dict[str, Any]:
        return dict(self._require())

    # ---- DPAPI "remember on this PC" ---------------------------------
    def remember_on_this_pc(self) -> bool:
        if not self.unlocked or self._key is None:
            raise VaultLocked("Unlock the vault before enabling remember-on-this-PC")
        wrapped = dpapi_protect(self._key)
        if wrapped is None:
            return False
        get_paths().assert_inside(self.dpapi_path)
        self.dpapi_path.write_bytes(wrapped)
        return True

    def unlock_with_dpapi(self) -> bool:
        if not self.dpapi_path.exists():
            return False
        try:
            key = dpapi_unprotect(self.dpapi_path.read_bytes())
        except Exception:
            return False
        if not key:
            return False
        data = read_json(self.vault_path, None)
        if not data:
            return False
        try:
            plaintext = AESGCM(key).decrypt(
                base64.b64decode(data["nonce"]), base64.b64decode(data["ciphertext"]), AAD
            )
            doc = json.loads(plaintext.decode("utf-8"))
        except Exception:
            return False
        if doc.get("check") != VAULT_CHECK:
            return False
        self._key = key
        self._secrets = doc.get("secrets", {})
        return True

    def forget_on_this_pc(self) -> None:
        try:
            if self.dpapi_path.exists():
                self.dpapi_path.unlink()
        except OSError:
            pass


# ---- Windows DPAPI via ctypes -----------------------------------------
def _blob(data: bytes):
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(data, len(data))
    return DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def dpapi_protect(data: bytes) -> bytes | None:
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(data, len(data))
    in_blob = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = DATA_BLOB()
    ok = crypt32.CryptProtectData(ctypes.byref(in_blob), "ColdPilot vault key", None, None, None, 0, ctypes.byref(out_blob))
    if not ok:
        return None
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def dpapi_unprotect(data: bytes) -> bytes | None:
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(data, len(data))
    in_blob = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = DATA_BLOB()
    ok = crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob))
    if not ok:
        return None
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


VAULT = Vault()
