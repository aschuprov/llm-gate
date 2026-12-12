"""Transport configuration and strict dict parsing."""

# pyright: strict

import os
from dataclasses import dataclass, fields
from typing import Any


@dataclass
class TransportConfig:
    """Configuration for one named HTTP egress route.

    Intentionally not frozen (mirrors ProviderConfig). TLS fields apply to ALL
    transport types — a corporate TLS interceptor can sit on a direct route too.
    """

    name: str                    # reference key used by providers
    type: str                    # "direct" | "http" | "socks5"
    url: str | None = None       # literal URL; required (XOR url_env) for http/socks5
    url_env: str | None = None   # env var NAME (mirrors api_key_env); XOR with url
    verify_ssl: bool = True      # False → httpx verify=False (knowing TLS acceptance)
    ca_bundle: str | None = None  # CA bundle file path → httpx verify=<path>

    def get_url(self) -> str | None:
        """Literal url when truthy, else the env var named by url_env, else None."""
        if self.url:
            return self.url
        if self.url_env:
            return os.environ.get(self.url_env)
        return None


_ALLOWED_KEYS = frozenset(f.name for f in fields(TransportConfig))
_REQUIRED_KEYS = ("name", "type")
_TYPES = ("direct", "http", "socks5")
_SCHEMES: dict[str, tuple[str, ...]] = {
    "http": ("http://", "https://"),
    "socks5": ("socks5://", "socks5h://"),
}


def transports_from_dicts(raw: list[dict[str, Any]]) -> list[TransportConfig]:
    """Build TransportConfig instances from raw dicts with strict validation.

    Raises:
        ValueError: On an unknown key (message names the key and the allowed key
            set), a missing required key (message names the transport and the
            key), an unknown type, contradictory url/url_env fields for the
            declared type, a scheme-vs-type mismatch on a literal url, or
            verify_ssl=False combined with ca_bundle.
    """
    configs: list[TransportConfig] = []
    for index, entry in enumerate(raw):
        label = entry.get("name", f"#{index}")
        unknown = set(entry) - _ALLOWED_KEYS
        if unknown:
            raise ValueError(
                f"transport {label!r}: unknown key(s) {sorted(unknown)}; "
                f"allowed keys: {sorted(_ALLOWED_KEYS)}"
            )
        for key in _REQUIRED_KEYS:
            if key not in entry:
                raise ValueError(f"transport {label!r}: missing required key {key!r}")
        t_type = entry["type"]
        if t_type not in _TYPES:
            raise ValueError(
                f"transport {label!r}: unknown type {t_type!r}; "
                f"allowed types: {list(_TYPES)}"
            )
        if t_type == "direct":
            for key in ("url", "url_env"):
                if key in entry:
                    raise ValueError(
                        f"transport {label!r}: key {key!r} is forbidden for "
                        f"type 'direct'"
                    )
        else:
            has_url, has_env = "url" in entry, "url_env" in entry
            if has_url and has_env:
                raise ValueError(
                    f"transport {label!r}: exactly one of 'url'/'url_env' "
                    f"required, got both"
                )
            if not has_url and not has_env:
                raise ValueError(
                    f"transport {label!r}: exactly one of 'url'/'url_env' "
                    f"required, got neither"
                )
            if has_url and not str(entry["url"]).startswith(_SCHEMES[t_type]):
                raise ValueError(
                    f"transport {label!r}: url for type {t_type!r} must start "
                    f"with one of {list(_SCHEMES[t_type])}, got {entry['url']!r}"
                )
        if not entry.get("verify_ssl", True) and entry.get("ca_bundle"):
            raise ValueError(
                f"transport {label!r}: contradictory — verify_ssl=False cannot "
                f"be combined with ca_bundle"
            )
        configs.append(TransportConfig(**entry))
    return configs
