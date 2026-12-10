"""Local UDP protocol client for Gree Versati devices."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import socket
from collections.abc import Sequence
from typing import Any

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad

from homeassistant.exceptions import HomeAssistantError

from .constants import CORE_BATCH_KEYS, DEFAULT_MAX_DATAGRAM_BYTES, TEMPERATURE_SENSORS

ENCRYPTION_ECB = "ECB"
ENCRYPTION_GCM = "GCM"

# Values observed in working open-source protocol implementations for GCM devices.
GCM_NONCE = b"\x54\x40\x78\x44\x49\x67\x5a\x51\x6c\x5e\x63\x13"
GCM_AAD = b"qualcomm-test"

_LOGGER = logging.getLogger(__name__)


class GreeVersatiClientError(HomeAssistantError):
    """Raised when protocol communication with the device fails."""


class GreeVersatiProtocolClient:
    """Minimal async UDP JSON client with AES pack support."""

    def __init__(
        self,
        host: str,
        port: int,
        device_id: str,
        key: str,
        timeout: float,
        retries: int,
    ) -> None:
        self._host = host
        self._port = port
        self._device_id = device_id
        self._timeout = timeout
        self._retries = retries
        self._key_bytes = self._validate_key(key)
        self._preferred_encryption: str | None = None
        self._preferred_get_payload: int | None = None
        self._preferred_set_payload: int | None = None

    @staticmethod
    def validate_key_string(key: str) -> bool:
        """Return True if key is valid for AES-128."""
        return len(key.encode("utf-8")) == 16

    @classmethod
    def _validate_key(cls, key: str) -> bytes:
        if not cls.validate_key_string(key):
            raise GreeVersatiClientError(
                "Invalid AES key length. Key must be exactly 16 bytes."
            )
        return key.encode("utf-8")

    async def async_get(self, keys: list[str]) -> dict[str, Any]:
        """Fetch selected parameters from the device."""
        if not keys:
            return {}

        _LOGGER.debug(
            "Requesting %s parameters using grouped core/temperature requests and sequential extras from device_id=%s host=%s",
            len(keys),
            self._device_id,
            self._host,
        )

        values: dict[str, Any] = {}
        remaining = list(dict.fromkeys(keys))

        core_keys = [key for key in remaining if key in CORE_BATCH_KEYS]
        if len(core_keys) > 1:
            values.update(await self._async_get_group_with_fallback(core_keys))
            remaining = [key for key in remaining if key not in core_keys]

        for _, hi_key, lo_key in TEMPERATURE_SENSORS:
            pair = [key for key in (hi_key, lo_key) if key in remaining]
            if len(pair) == 2:
                values.update(await self._async_get_group_with_fallback(pair))
                remaining = [key for key in remaining if key not in pair]

        for key in remaining:
            await self._async_update_single_value(key, values)

        if not values:
            raise GreeVersatiClientError(
                "Device returned no usable parameters; treating poll as failed"
            )
        return values

    async def _async_get_group_with_fallback(self, keys: list[str]) -> dict[str, Any]:
        """Fetch a group together, falling back to individual requests if needed."""
        try:
            values = await self._async_get_parameters(keys, batch=True)
        except GreeVersatiClientError as err:
            _LOGGER.debug(
                "Grouped request failed for %s keys on device_id=%s; retrying individually: %s",
                len(keys),
                self._device_id,
                err,
            )
            values = {}

        missing_keys = [key for key in keys if key not in values]
        for key in missing_keys:
            await self._async_update_single_value(key, values)
        return values

    async def _async_update_single_value(
        self,
        key: str,
        values: dict[str, Any],
    ) -> None:
        """Add one parameter to values, skipping keys the device will not return."""
        try:
            values.update(await self._async_get_single(key))
        except GreeVersatiClientError as err:
            _LOGGER.warning("Skipping key %s: %s", key, err)

    async def _async_get_single(self, key: str) -> dict[str, Any]:
        """Fetch one parameter using all supported protocol fallbacks."""
        return await self._async_get_parameters([key])

    async def _async_get_parameters(
        self,
        keys: list[str],
        *,
        batch: bool = False,
    ) -> dict[str, Any]:
        """Fetch parameters using compatible request formats."""
        # Request format mirrors known working client behavior for Versati:
        # prefer `cols` + `mac`, then fallback to `opt` variants for compatibility.
        attempts: tuple[dict[str, Any], ...] = (
            {"t": "status", "mac": self._device_id, "cols": keys},
            {"t": "status", "uid": 0, "mac": self._device_id, "cols": keys},
            {"t": "status", "mac": self._device_id, "opt": keys},
            {"t": "status", "uid": 0, "opt": keys},
        )

        last_error: GreeVersatiClientError | None = None
        payload_order = list(range(len(attempts)))
        if self._preferred_get_payload is not None:
            payload_order.remove(self._preferred_get_payload)
            payload_order.insert(0, self._preferred_get_payload)

        encryptions = self._candidate_encryptions()
        if batch and self._preferred_encryption is not None:
            encryptions = (self._preferred_encryption,)
        if batch and self._preferred_get_payload is not None:
            payload_order = [self._preferred_get_payload]
        elif batch:
            payload_order = [payload_order[0]]

        for encryption in encryptions:
            for payload_index in payload_order:
                payload = attempts[payload_index]
                try:
                    request = self._build_outer_message(payload, encryption)
                    is_preferred = (
                        encryption == self._preferred_encryption
                        and payload_index == self._preferred_get_payload
                    )
                    response = await self._async_request(
                        request,
                        encryption,
                        retries=self._retries if is_preferred and not batch else 0,
                    )
                    values = self._extract_values(response)
                    if values:
                        _LOGGER.debug(
                            "Received %s parameters using encryption=%s from device_id=%s",
                            len([key for key in keys if key in values]),
                            encryption,
                            self._device_id,
                        )
                        self._preferred_encryption = encryption
                        self._preferred_get_payload = payload_index
                        return {key: values[key] for key in keys if key in values}
                except GreeVersatiClientError as err:
                    _LOGGER.debug(
                        "Get attempt failed for device_id=%s encryption=%s payload_keys=%s: %s",
                        self._device_id,
                        encryption,
                        list(payload.keys()),
                        err,
                    )
                    last_error = err

        if last_error is not None:
            raise last_error

        raise GreeVersatiClientError(
            f"Device response did not include requested values for keys={keys}"
        )

    async def async_set(self, params: dict[str, Any]) -> None:
        """Set one or more parameters on the device."""
        if not params:
            return

        _LOGGER.debug(
            "Setting keys on device_id=%s host=%s: %s",
            self._device_id,
            self._host,
            list(params.keys()),
        )

        keys = list(params.keys())
        payloads: tuple[dict[str, Any], ...] = (
            {
                "t": "cmd",
                "opt": keys,
                "p": [params[key] for key in keys],
            },
            {
                "t": "cmd",
                "mac": self._device_id,
                "opt": keys,
                "p": [params[key] for key in keys],
            },
            {
                "t": "cmd",
                "uid": 0,
                "mac": self._device_id,
                "opt": keys,
                "p": [params[key] for key in keys],
            },
        )
        last_error: GreeVersatiClientError | None = None
        payload_order = list(range(len(payloads)))
        if self._preferred_set_payload is not None:
            payload_order.remove(self._preferred_set_payload)
            payload_order.insert(0, self._preferred_set_payload)

        for encryption in self._candidate_encryptions():
            for payload_index in payload_order:
                payload = payloads[payload_index]
                try:
                    request = self._build_outer_message(payload, encryption)
                    is_preferred = (
                        encryption == self._preferred_encryption
                        and payload_index == self._preferred_set_payload
                    )
                    response = await self._async_request(
                        request,
                        encryption,
                        retries=self._retries if is_preferred else 0,
                    )
                    status = response.get("r")
                    if isinstance(status, int) and status not in (0, 200):
                        raise GreeVersatiClientError(
                            f"Device returned error code: {status}"
                        )
                    self._preferred_encryption = encryption
                    self._preferred_set_payload = payload_index
                    return
                except GreeVersatiClientError as err:
                    _LOGGER.debug(
                        "Set attempt failed for device_id=%s encryption=%s payload_keys=%s: %s",
                        self._device_id,
                        encryption,
                        list(payload.keys()),
                        err,
                    )
                    last_error = err

        if last_error is not None:
            raise last_error
        raise GreeVersatiClientError("Failed to set parameters")

    def _candidate_encryptions(self) -> tuple[str, ...]:
        if self._preferred_encryption == ENCRYPTION_GCM:
            return (ENCRYPTION_GCM, ENCRYPTION_ECB)
        if self._preferred_encryption == ENCRYPTION_ECB:
            return (ENCRYPTION_ECB, ENCRYPTION_GCM)
        return (ENCRYPTION_ECB, ENCRYPTION_GCM)

    def _build_outer_message(self, pack_payload: dict[str, Any], encryption: str) -> str:
        encrypted_pack, tag = self._encrypt_pack(pack_payload, encryption)
        message = {
            "cid": "app",
            # Keep i=0 for maximum compatibility with known working CLI behavior.
            "i": 0,
            "t": "pack",
            "uid": 0,
            "tcid": self._device_id,
            "pack": encrypted_pack,
        }
        if tag is not None:
            message["tag"] = tag
        return json.dumps(message, separators=(",", ":"))

    def _encrypt_pack(self, payload: dict[str, Any], encryption: str) -> tuple[str, str | None]:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        if encryption == ENCRYPTION_GCM:
            cipher = AES.new(self._key_bytes, AES.MODE_GCM, nonce=GCM_NONCE)
            cipher.update(GCM_AAD)
            encrypted, tag = cipher.encrypt_and_digest(raw)
            return (
                base64.b64encode(encrypted).decode("ascii"),
                base64.b64encode(tag).decode("ascii"),
            )

        cipher = AES.new(self._key_bytes, AES.MODE_ECB)
        encrypted = cipher.encrypt(pad(raw, AES.block_size, style="pkcs7"))
        return base64.b64encode(encrypted).decode("ascii"), None

    def _decrypt_pack(
        self,
        packed_value: str,
        tag_value: str | None,
        encryption: str,
    ) -> dict[str, Any]:
        try:
            if encryption == ENCRYPTION_GCM:
                if not tag_value:
                    raise GreeVersatiClientError("Missing GCM tag in response")
                cipher = AES.new(self._key_bytes, AES.MODE_GCM, nonce=GCM_NONCE)
                cipher.update(GCM_AAD)
                decrypted = cipher.decrypt_and_verify(
                    base64.b64decode(packed_value),
                    base64.b64decode(tag_value),
                )
                # Some firmwares append 0xFF padding bytes.
                decoded = decrypted.replace(b"\xff", b"").decode("utf-8")
                return json.loads(decoded)

            encrypted = base64.b64decode(packed_value)
            cipher = AES.new(self._key_bytes, AES.MODE_ECB)
            decrypted_raw = cipher.decrypt(encrypted)
            try:
                decrypted = unpad(decrypted_raw, AES.block_size, style="pkcs7")
            except ValueError:
                # Some firmwares append non-PKCS garbage; trim to last JSON terminator.
                decrypted = decrypted_raw[: decrypted_raw.rfind(b"}") + 1]

            return json.loads(decrypted.decode("utf-8"))
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as err:
            raise GreeVersatiClientError(
                "Failed to decrypt and parse response pack"
            ) from err

    async def _async_request(
        self,
        message: str,
        encryption: str,
        retries: int | None = None,
    ) -> dict[str, Any]:
        payload = message.encode("utf-8")
        last_error: Exception | None = None
        attempt_count = (self._retries if retries is None else retries) + 1

        for _attempt in range(attempt_count):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setblocking(False)
            try:
                loop = asyncio.get_running_loop()
                await loop.sock_sendto(sock, payload, (self._host, self._port))
                response_bytes, _ = await asyncio.wait_for(
                    loop.sock_recvfrom(sock, DEFAULT_MAX_DATAGRAM_BYTES),
                    timeout=self._timeout,
                )
                return self._parse_response(response_bytes, encryption)
            except (asyncio.TimeoutError, OSError, GreeVersatiClientError) as err:
                _LOGGER.debug(
                    "UDP attempt %s/%s failed for host=%s port=%s encryption=%s: %r (%s)",
                    _attempt + 1,
                    attempt_count,
                    self._host,
                    self._port,
                    encryption,
                    err,
                    type(err).__name__,
                )
                last_error = err
            finally:
                sock.close()

        raise GreeVersatiClientError(
            f"No valid response from device after {attempt_count} attempts"
        ) from last_error

    def _parse_response(self, response_bytes: bytes, encryption: str) -> dict[str, Any]:
        try:
            decoded = response_bytes.decode("utf-8", errors="ignore")
            start = decoded.find("{")
            end = decoded.rfind("}")
            if start == -1 or end == -1 or end < start:
                raise GreeVersatiClientError(
                    "Response did not contain valid JSON envelope"
                )
            message = json.loads(decoded[start : end + 1])
        except (UnicodeDecodeError, json.JSONDecodeError) as err:
            raise GreeVersatiClientError("Failed to decode response JSON") from err

        if isinstance(message, dict):
            if "pack" in message and isinstance(message["pack"], str):
                tag_value = message.get("tag")
                return self._decrypt_pack(
                    message["pack"],
                    tag_value if isinstance(tag_value, str) else None,
                    encryption,
                )
            return message

        raise GreeVersatiClientError("Unexpected response format")

    @staticmethod
    def _extract_values(payload: dict[str, Any]) -> dict[str, Any]:
        if "dat" in payload and isinstance(payload["dat"], dict):
            return payload["dat"]

        if isinstance(payload.get("cols"), list) and isinstance(
            payload.get("dat"), list
        ):
            cols: list[Any] = payload["cols"]
            dat: list[Any] = payload["dat"]
            return {
                key: value
                for key, value in zip(cols, dat, strict=False)
                if isinstance(key, str)
            }

        opts: Sequence[str] | None = None
        if isinstance(payload.get("opt"), list):
            opts = payload["opt"]
        elif isinstance(payload.get("cols"), list):
            opts = payload["cols"]

        raw_values: Sequence[Any] | None = None
        if isinstance(payload.get("p"), list):
            raw_values = payload["p"]
        elif isinstance(payload.get("val"), list):
            raw_values = payload["val"]

        if opts is not None and raw_values is not None:
            return {
                key: value
                for key, value in zip(opts, raw_values, strict=False)
                if isinstance(key, str)
            }

        # Fallback: if values are already flattened in the payload.
        direct: dict[str, Any] = {}
        for key, value in payload.items():
            if isinstance(key, str) and key not in {
                "t",
                "r",
                "mac",
                "opt",
                "p",
                "dat",
                "cols",
            }:
                direct[key] = value
        if direct:
            return direct

        return {}
