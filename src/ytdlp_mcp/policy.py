from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .errors import PolicyError

DEFAULT_OUTPUT_ROOT = "downloads"
DEFAULT_MAX_PLAYLIST_ITEMS = 20
DEFAULT_MAX_CONCURRENT_JOBS = 2
DEFAULT_MAX_LOG_LINES = 200
DEFAULT_EGRESS_COOLDOWN_SECONDS = 3600
# Live/post-live media: how often to re-check whether the VOD is ready, and
# how long a job may wait in total before giving up.
DEFAULT_LIVE_WAIT_INTERVAL_SECONDS = 600.0
DEFAULT_LIVE_WAIT_TIMEOUT_SECONDS = 36 * 3600.0
EGRESS_PROFILE_TYPES = {"proxy", "external_vpn"}
EGRESS_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


@dataclass(frozen=True, slots=True)
class EgressProfile:
    name: str
    type: str = "proxy"
    proxy: str | None = None
    enabled: bool = True
    description: str | None = None
    provider: str | None = None
    region: str | None = None
    country: str | None = None
    country_code: str | None = None

    def __post_init__(self) -> None:
        name = self.name.strip() if isinstance(self.name, str) else ""
        if not EGRESS_PROFILE_NAME_RE.match(name):
            raise PolicyError(
                "egress profile names may only contain letters, numbers, '_', '-' or '.'."
            )
        object.__setattr__(self, "name", name)

        profile_type = self.type.strip().lower() if isinstance(self.type, str) else ""
        if profile_type not in EGRESS_PROFILE_TYPES:
            allowed = ", ".join(sorted(EGRESS_PROFILE_TYPES))
            raise PolicyError(f"egress profile type must be one of: {allowed}.")
        object.__setattr__(self, "type", profile_type)
        object.__setattr__(self, "proxy", normalize_proxy_url(self.proxy))

        if not isinstance(self.enabled, bool):
            raise PolicyError("egress profile enabled must be a boolean.")
        if self.description is not None and not isinstance(self.description, str):
            raise PolicyError("egress profile description must be a string.")
        object.__setattr__(self, "provider", _normalize_optional_label(self.provider, "provider"))
        object.__setattr__(self, "region", _normalize_optional_label(self.region, "region"))
        object.__setattr__(self, "country", _normalize_optional_label(self.country, "country"))
        object.__setattr__(
            self,
            "country_code",
            normalize_country_code(self.country_code, key="country_code"),
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "type": self.type,
            "proxy": redact_proxy_url(self.proxy),
            "enabled": self.enabled,
            "description": self.description,
            "provider": self.provider,
            "region": self.region,
            "country": self.country,
            "country_code": self.country_code,
        }


@dataclass(frozen=True, slots=True)
class Policy:
    output_root: Path = field(default_factory=lambda: Path(DEFAULT_OUTPUT_ROOT))
    job_db_path: Path | None = None
    egress_state_path: Path | None = None
    download_archive_path: Path | None = None
    ffmpeg_location: Path | None = None
    js_runtimes: tuple[str, ...] = ()
    remote_components: tuple[str, ...] = ()
    proxy: str | None = None
    require_proxy: bool = False
    active_egress_profile: str | None = None
    egress_profiles: tuple[EgressProfile, ...] = ()
    egress_cooldown_seconds: int = DEFAULT_EGRESS_COOLDOWN_SECONDS
    allow_local_urls: bool = False
    allowed_domains: tuple[str, ...] = ()
    blocked_domains: tuple[str, ...] = ()
    max_playlist_items: int = DEFAULT_MAX_PLAYLIST_ITEMS
    max_concurrent_jobs: int = DEFAULT_MAX_CONCURRENT_JOBS
    max_log_lines: int = DEFAULT_MAX_LOG_LINES
    live_wait_interval_seconds: float = DEFAULT_LIVE_WAIT_INTERVAL_SECONDS
    live_wait_timeout_seconds: float = DEFAULT_LIVE_WAIT_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        object.__setattr__(self, "output_root", Path(self.output_root))
        if self.job_db_path is not None:
            object.__setattr__(self, "job_db_path", Path(self.job_db_path))
        if self.egress_state_path is not None:
            object.__setattr__(self, "egress_state_path", Path(self.egress_state_path))
        if self.download_archive_path is not None:
            object.__setattr__(self, "download_archive_path", Path(self.download_archive_path))
        if self.ffmpeg_location is not None:
            object.__setattr__(self, "ffmpeg_location", Path(self.ffmpeg_location))
        object.__setattr__(self, "js_runtimes", normalize_js_runtimes(self.js_runtimes))
        object.__setattr__(
            self,
            "remote_components",
            normalize_remote_components(self.remote_components),
        )
        profiles = normalize_egress_profiles(self.egress_profiles)
        object.__setattr__(self, "egress_profiles", profiles)

        active_profile_name = _normalize_optional_profile_name(self.active_egress_profile)
        object.__setattr__(self, "active_egress_profile", active_profile_name)
        active_profile = _find_egress_profile(profiles, active_profile_name)
        proxy = normalize_proxy_url(self.proxy)
        if active_profile and active_profile.type == "proxy" and active_profile.proxy and not proxy:
            proxy = active_profile.proxy
        object.__setattr__(self, "proxy", proxy)
        object.__setattr__(self, "allowed_domains", normalize_domain_list(self.allowed_domains))
        object.__setattr__(self, "blocked_domains", normalize_domain_list(self.blocked_domains))

    @classmethod
    def from_env(cls) -> Policy:
        output_root = Path(os.environ.get("YTDLP_MCP_OUTPUT_ROOT", DEFAULT_OUTPUT_ROOT))
        return cls(
            output_root=output_root,
            job_db_path=_env_path("YTDLP_MCP_JOB_DB_PATH"),
            egress_state_path=_env_path("YTDLP_MCP_EGRESS_STATE_PATH"),
            download_archive_path=_env_path("YTDLP_MCP_DOWNLOAD_ARCHIVE_PATH"),
            ffmpeg_location=_env_path("YTDLP_MCP_FFMPEG_LOCATION"),
            js_runtimes=_env_list("YTDLP_MCP_JS_RUNTIMES"),
            remote_components=_env_list("YTDLP_MCP_REMOTE_COMPONENTS"),
            proxy=_env_optional_string("YTDLP_MCP_PROXY"),
            require_proxy=_env_bool("YTDLP_MCP_REQUIRE_PROXY", default=False),
            active_egress_profile=_env_optional_string("YTDLP_MCP_ACTIVE_EGRESS_PROFILE"),
            egress_cooldown_seconds=_env_int(
                "YTDLP_MCP_EGRESS_COOLDOWN_SECONDS",
                default=DEFAULT_EGRESS_COOLDOWN_SECONDS,
                minimum=1,
            ),
            allow_local_urls=_env_bool("YTDLP_MCP_ALLOW_LOCAL_URLS", default=False),
            allowed_domains=_env_list("YTDLP_MCP_ALLOWED_DOMAINS"),
            blocked_domains=_env_list("YTDLP_MCP_BLOCKED_DOMAINS"),
            max_playlist_items=_env_int(
                "YTDLP_MCP_MAX_PLAYLIST_ITEMS",
                default=DEFAULT_MAX_PLAYLIST_ITEMS,
                minimum=1,
            ),
            max_concurrent_jobs=_env_int(
                "YTDLP_MCP_MAX_CONCURRENT_JOBS",
                default=DEFAULT_MAX_CONCURRENT_JOBS,
                minimum=1,
            ),
            max_log_lines=_env_int(
                "YTDLP_MCP_MAX_LOG_LINES",
                default=DEFAULT_MAX_LOG_LINES,
                minimum=1,
            ),
            live_wait_interval_seconds=_env_float(
                "YTDLP_MCP_LIVE_WAIT_INTERVAL_SECONDS",
                default=DEFAULT_LIVE_WAIT_INTERVAL_SECONDS,
            ),
            live_wait_timeout_seconds=_env_float(
                "YTDLP_MCP_LIVE_WAIT_TIMEOUT_SECONDS",
                default=DEFAULT_LIVE_WAIT_TIMEOUT_SECONDS,
            ),
        )

    @property
    def resolved_output_root(self) -> Path:
        return self.output_root.expanduser().resolve()

    def as_dict(self) -> dict[str, object]:
        job_db_path = self.resolved_job_db_path
        egress_state_path = self.resolved_egress_state_path
        download_archive_path = self.resolved_download_archive_path
        return {
            "output_root": str(self.resolved_output_root),
            "job_db_path": str(job_db_path) if job_db_path else None,
            "egress_state_path": str(egress_state_path) if egress_state_path else None,
            "download_archive_path": (
                str(download_archive_path) if download_archive_path else None
            ),
            "ffmpeg_location": (
                str(self.resolved_ffmpeg_location) if self.resolved_ffmpeg_location else None
            ),
            "js_runtimes": list(self.js_runtimes),
            "remote_components": list(self.remote_components),
            "proxy": redact_proxy_url(self.proxy),
            "require_proxy": self.require_proxy,
            "active_egress_profile": self.active_egress_profile,
            "egress_profiles": [profile.as_dict() for profile in self.egress_profiles],
            "egress_cooldown_seconds": self.egress_cooldown_seconds,
            "allow_local_urls": self.allow_local_urls,
            "allowed_domains": list(self.allowed_domains),
            "blocked_domains": list(self.blocked_domains),
            "max_playlist_items": self.max_playlist_items,
            "max_concurrent_jobs": self.max_concurrent_jobs,
            "max_log_lines": self.max_log_lines,
            "live_wait_interval_seconds": self.live_wait_interval_seconds,
            "live_wait_timeout_seconds": self.live_wait_timeout_seconds,
        }

    @property
    def resolved_job_db_path(self) -> Path | None:
        if self.job_db_path is None:
            return None
        return self.job_db_path.expanduser().resolve()

    @property
    def resolved_egress_state_path(self) -> Path | None:
        if self.egress_state_path is None:
            return None
        return self.egress_state_path.expanduser().resolve()

    @property
    def resolved_download_archive_path(self) -> Path | None:
        if self.download_archive_path is None:
            return None
        return self.download_archive_path.expanduser().resolve()

    @property
    def resolved_ffmpeg_location(self) -> Path | None:
        if self.ffmpeg_location is None:
            return None
        return self.ffmpeg_location.expanduser().resolve()

    def active_egress(self) -> EgressProfile | None:
        return _find_egress_profile(self.egress_profiles, self.active_egress_profile)

    def egress_profile(self, name: str | None) -> EgressProfile | None:
        return _find_egress_profile(
            self.egress_profiles,
            _normalize_optional_profile_name(name),
        )


def validate_url(url: str, policy: Policy) -> str:
    url = (url or "").strip()
    if not url:
        raise PolicyError("URL is required.")

    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise PolicyError("Only http and https URLs are allowed.")
    if not parsed.hostname:
        raise PolicyError("URL must include a hostname.")

    hostname = parsed.hostname.strip().lower().rstrip(".")
    if not policy.allow_local_urls and _is_local_hostname(hostname):
        raise PolicyError("Local or private network URLs are blocked by default.")
    if _domain_matches(hostname, policy.blocked_domains):
        raise PolicyError("URL hostname is blocked by server policy.")
    if policy.allowed_domains and not _domain_matches(hostname, policy.allowed_domains):
        raise PolicyError("URL hostname is not in the allowed domain list.")

    return url


def normalize_domain_list(domains: object) -> tuple[str, ...]:
    if domains is None:
        return ()
    if isinstance(domains, str):
        candidates = [item.strip() for item in domains.split(",")]
    else:
        try:
            candidates = list(domains)  # type: ignore[arg-type]
        except TypeError as exc:
            raise PolicyError("domain lists must be a list of strings.") from exc

    normalized: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        domain = _normalize_domain(candidate)
        if domain and domain not in seen:
            normalized.append(domain)
            seen.add(domain)
    return tuple(normalized)


def normalize_js_runtimes(runtimes: object) -> tuple[str, ...]:
    if runtimes is None:
        return ()
    if isinstance(runtimes, str):
        candidates = [item.strip() for item in runtimes.split(",")]
    else:
        try:
            candidates = list(runtimes)  # type: ignore[arg-type]
        except TypeError as exc:
            raise PolicyError(
                "js_runtimes must be a list of runtime names or runtime:path values."
            ) from exc

    normalized: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        if not isinstance(candidate, str):
            raise PolicyError("js_runtimes must be a list of strings.")
        value = candidate.strip()
        if not value:
            continue
        runtime_name = value.split(":", 1)[0].strip().lower()
        if not runtime_name or any(
            ch not in "abcdefghijklmnopqrstuvwxyz0123456789_-" for ch in runtime_name
        ):
            raise PolicyError("js_runtimes entries must look like 'deno' or 'deno:/path'.")
        key = value.lower()
        if key not in seen:
            normalized.append(value)
            seen.add(key)
    return tuple(normalized)


def normalize_remote_components(components: object) -> tuple[str, ...]:
    if components is None:
        return ()
    if isinstance(components, str):
        candidates = [item.strip() for item in components.split(",")]
    else:
        try:
            candidates = list(components)  # type: ignore[arg-type]
        except TypeError as exc:
            raise PolicyError("remote_components must be a list of component names.") from exc

    normalized: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        if not isinstance(candidate, str):
            raise PolicyError("remote_components must be a list of strings.")
        value = candidate.strip().lower()
        if not value:
            continue
        if any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789_:-" for ch in value):
            raise PolicyError("remote_components entries must look like 'ejs:github'.")
        if value not in seen:
            normalized.append(value)
            seen.add(value)
    return tuple(normalized)


def normalize_egress_profiles(profiles: object) -> tuple[EgressProfile, ...]:
    if profiles is None:
        return ()

    if isinstance(profiles, tuple) and all(isinstance(item, EgressProfile) for item in profiles):
        seen: set[str] = set()
        for profile in profiles:
            if profile.name in seen:
                raise PolicyError(f"Duplicate egress profile name: {profile.name}")
            seen.add(profile.name)
        return profiles

    raw_profiles: list[dict[str, Any]] = []
    if isinstance(profiles, Mapping):
        for name, payload in profiles.items():
            if not isinstance(payload, Mapping):
                raise PolicyError("egress profile entries must be objects.")
            item = dict(payload)
            item.setdefault("name", name)
            raw_profiles.append(item)
    else:
        try:
            candidates = list(profiles)  # type: ignore[arg-type]
        except TypeError as exc:
            raise PolicyError("egress_profiles must be a list or object.") from exc
        for payload in candidates:
            if not isinstance(payload, Mapping):
                raise PolicyError("egress profile entries must be objects.")
            raw_profiles.append(dict(payload))

    normalized: list[EgressProfile] = []
    seen: set[str] = set()
    for payload in raw_profiles:
        try:
            profile = EgressProfile(
                name=payload["name"],
                type=payload.get("type", "proxy"),
                proxy=payload.get("proxy"),
                enabled=payload.get("enabled", True),
                description=payload.get("description"),
                provider=payload.get("provider"),
                region=payload.get("region"),
                country=payload.get("country"),
                country_code=payload.get("country_code"),
            )
        except KeyError as exc:
            raise PolicyError("egress profile entries must include a name.") from exc
        if profile.name in seen:
            raise PolicyError(f"Duplicate egress profile name: {profile.name}")
        normalized.append(profile)
        seen.add(profile.name)
    return tuple(normalized)


def normalize_country_code(value: object, *, key: str = "country_code") -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise PolicyError(f"{key} must be a string.")
    code = value.strip().upper()
    if not code:
        return None
    if not re.fullmatch(r"[A-Z]{2}", code):
        raise PolicyError(f"{key} must be an ISO 3166-1 alpha-2 country code.")
    return code


def normalize_country_name(value: object, *, key: str = "country") -> str | None:
    return _normalize_optional_label(value, key)


def normalize_proxy_url(proxy: object) -> str | None:
    if proxy is None:
        return None
    if not isinstance(proxy, str):
        raise PolicyError("proxy must be a string.")

    value = proxy.strip()
    if not value:
        return None
    if "\x00" in value:
        raise PolicyError("proxy cannot contain NUL bytes.")

    parsed = urlparse(value)
    allowed_schemes = {"http", "https", "socks4", "socks4a", "socks5", "socks5h"}
    if parsed.scheme not in allowed_schemes:
        allowed = ", ".join(sorted(allowed_schemes))
        raise PolicyError(f"proxy scheme must be one of: {allowed}.")
    if not parsed.hostname:
        raise PolicyError("proxy must include a hostname.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise PolicyError("proxy port must be between 1 and 65535.") from exc
    if port is not None and not 1 <= port <= 65535:
        raise PolicyError("proxy port must be between 1 and 65535.")

    return value


def redact_proxy_url(proxy: str | None) -> str | None:
    if not proxy:
        return None

    parsed = urlparse(proxy)
    if parsed.username is None and parsed.password is None:
        return proxy

    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"<redacted>@{host}"
    if parsed.port is not None:
        netloc = f"{netloc}:{parsed.port}"
    return parsed._replace(netloc=netloc).geturl()


def require_outbound_proxy(policy: Policy) -> str | None:
    active_profile = policy.active_egress()
    if policy.active_egress_profile and active_profile is None:
        raise PolicyError(f"Active egress profile does not exist: {policy.active_egress_profile}")
    if active_profile and not active_profile.enabled:
        raise PolicyError(f"Active egress profile is disabled: {active_profile.name}")
    if active_profile and active_profile.type == "proxy" and not active_profile.proxy:
        raise PolicyError(
            f"Active proxy egress profile has no proxy configured: {active_profile.name}"
        )

    if policy.require_proxy and not policy.proxy:
        raise PolicyError("Outbound proxy is required by policy but no proxy is configured.")
    return policy.proxy


def validate_playlist_items(playlist_items: str | None, policy: Policy) -> str | None:
    if playlist_items is None or playlist_items == "":
        return f"1-{policy.max_playlist_items}"

    value = playlist_items.strip()
    if not value:
        return f"1-{policy.max_playlist_items}"

    # yt-dlp supports ranges such as "1-5" and comma lists. The MVP keeps this
    # intentionally narrower so the server can enforce an upper bound reliably.
    if value.isdigit():
        number = int(value)
        if number < 1 or number > policy.max_playlist_items:
            raise PolicyError(
                f"playlist_items must be between 1 and {policy.max_playlist_items}."
            )
        return str(number)

    if "-" in value:
        start_text, end_text = value.split("-", 1)
        if not start_text.isdigit() or not end_text.isdigit():
            raise PolicyError("playlist_items ranges must look like '1-5'.")
        start = int(start_text)
        end = int(end_text)
        if start < 1 or end < start or end > policy.max_playlist_items:
            raise PolicyError(
                f"playlist_items range must stay within 1-{policy.max_playlist_items}."
            )
        return f"{start}-{end}"

    raise PolicyError("playlist_items must be a number or a simple range such as '1-5'.")


def validate_output_template(output_template: str | None) -> str:
    template = (output_template or "%(title).200B [%(id)s].%(ext)s").strip()
    if not template:
        raise PolicyError("output_template cannot be empty.")

    path = Path(template)
    if path.is_absolute():
        raise PolicyError("output_template must be relative to the output root.")
    if any(part == ".." for part in path.parts):
        raise PolicyError("output_template cannot contain '..' path traversal.")
    if "\x00" in template:
        raise PolicyError("output_template cannot contain NUL bytes.")

    return template


def safe_child_path(policy: Policy, *parts: str) -> Path:
    root = policy.resolved_output_root
    candidate = root.joinpath(*parts).expanduser().resolve()
    if candidate != root and root not in candidate.parents:
        raise PolicyError("Resolved path escapes the configured output root.")
    return candidate


def _is_local_hostname(hostname: str) -> bool:
    if hostname in {"localhost", "localhost.localdomain"} or hostname.endswith(".localhost"):
        return True

    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        return False

    return any(
        (
            address.is_private,
            address.is_loopback,
            address.is_link_local,
            address.is_multicast,
            address.is_reserved,
            address.is_unspecified,
        )
    )


def _domain_matches(hostname: str, domains: tuple[str, ...]) -> bool:
    normalized_hostname = hostname.lower().rstrip(".")
    return any(
        normalized_hostname == domain or normalized_hostname.endswith(f".{domain}")
        for domain in domains
    )


def _normalize_optional_profile_name(name: str | None) -> str | None:
    if name is None:
        return None
    if not isinstance(name, str):
        raise PolicyError("active_egress_profile must be a string.")
    value = name.strip()
    if not value:
        return None
    if not EGRESS_PROFILE_NAME_RE.match(value):
        raise PolicyError(
            "active_egress_profile may only contain letters, numbers, '_', '-' or '.'."
        )
    return value


def _normalize_optional_label(value: object, key: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise PolicyError(f"egress profile {key} must be a string.")
    normalized = " ".join(value.strip().split())
    if not normalized:
        return None
    if "\x00" in normalized:
        raise PolicyError(f"egress profile {key} cannot contain NUL bytes.")
    if len(normalized) > 128:
        raise PolicyError(f"egress profile {key} must be 128 characters or fewer.")
    return normalized


def _find_egress_profile(
    profiles: tuple[EgressProfile, ...],
    name: str | None,
) -> EgressProfile | None:
    if not name:
        return None
    return next((profile for profile in profiles if profile.name == name), None)


def _normalize_domain(domain: object) -> str:
    if not isinstance(domain, str):
        raise PolicyError("domain list entries must be strings.")

    value = domain.strip().lower().removeprefix(".").rstrip(".")
    if not value:
        return ""
    if "://" in value or "/" in value or "@" in value or ":" in value:
        raise PolicyError(f"Invalid domain entry: {domain}")

    labels = value.split(".")
    for label in labels:
        if not label:
            raise PolicyError(f"Invalid domain entry: {domain}")
        if len(label) > 63:
            raise PolicyError(f"Invalid domain entry: {domain}")
        if label.startswith("-") or label.endswith("-"):
            raise PolicyError(f"Invalid domain entry: {domain}")
        if not all(ch.isascii() and (ch.isalnum() or ch == "-") for ch in label):
            raise PolicyError(f"Invalid domain entry: {domain}")
    return value


def _env_bool(name: str, *, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_optional_string(name: str) -> str | None:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return None
    return value


def _env_float(name: str, *, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise PolicyError(f"{name} must be a number.") from exc
    if value <= 0:
        raise PolicyError(f"{name} must be greater than 0.")
    return value


def _env_int(name: str, *, default: int, minimum: int) -> int:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    try:
        parsed = int(value)
    except ValueError as exc:
        raise PolicyError(f"{name} must be an integer.") from exc
    if parsed < minimum:
        raise PolicyError(f"{name} must be at least {minimum}.")
    return parsed


def _env_list(name: str) -> tuple[str, ...]:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return ()
    return normalize_domain_list(value)


def _env_path(name: str) -> Path | None:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return None
    return Path(value)
