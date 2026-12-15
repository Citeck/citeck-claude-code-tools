"""Shared HTTP client for Citeck ECOS Spring Boot Admin & Actuator endpoints.

Discovers services and instances via Spring Boot Admin (/gateway/eapps/admin)
and proxies actuator calls to a specific instance
(/gateway/eapps/admin/instances/{instanceId}/actuator/{endpoint}), with
automatic fallback to direct gateway routing (/gateway/{service}/management/...).

All calls authenticate via lib.auth (persistent OIDC PKCE / Basic token cache)
and honor lib.guards.check_server_allowed.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import ipaddress
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import auth, config, guards

SBA_APPLICATIONS_PATH = "/gateway/eapps/admin/applications"
SBA_INSTANCES_PATH = "/gateway/eapps/admin/instances"

# Spring Boot Admin returns an empty propertySources list on /env when given
# plain "application/json"; advertising the actuator v3 media type fixes it.
ACTUATOR_JSON_ACCEPT = "application/vnd.spring-boot.actuator.v3+json, application/json, */*"
ACTUATOR_TEXT_ACCEPT = "text/plain, */*"

DEFAULT_TIMEOUT = 30
LOGFILE_TIMEOUT = 45
MAX_LOGFILE_TAIL_KB = 1024
MAX_LOGFILE_FALLBACK_BYTES = 2 * 1024 * 1024

VALID_LOG_LEVELS = frozenset({"TRACE", "DEBUG", "INFO", "WARN", "ERROR", "OFF"})
RESET_LEVEL_ALIASES = frozenset({"", "RESET", "NULL", "DEFAULT", "INHERIT"})
INSPECT_ENDPOINTS = frozenset({"caches", "scheduledtasks", "mappings", "conditions", "jhi-metrics"})

_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_LOGGER_RE = re.compile(r"^[A-Za-z0-9._$:/-]+$")
_SAFE_PROPERTY_RE = re.compile(r"^[A-Za-z0-9._\[\]-]+$")

# Matches ANSI CSI color/style escape sequences emitted by Logback CONSOLE_LOG_PATTERN
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

# Matches the start of a typical Spring Boot / Logback log entry:
#   2026-12-14 12:34:56.789  INFO ...
#   2026-12-14T12:34:56.789Z INFO ...
_LOG_ENTRY_START_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}")

_SNAPSHOT_METRIC_SPECS: list[tuple[str, str, list[str] | None]] = [
    ("uptime", "process.uptime", None),
    ("cpu_count", "system.cpu.count", None),
    ("cpu_system", "system.cpu.usage", None),
    ("cpu_process", "process.cpu.usage", None),
    ("load_1m", "system.load.average.1m", None),
    ("heap_used", "jvm.memory.used", ["area:heap"]),
    ("heap_max", "jvm.memory.max", ["area:heap"]),
    ("heap_committed", "jvm.memory.committed", ["area:heap"]),
    ("nonheap_used", "jvm.memory.used", ["area:nonheap"]),
    ("nonheap_max", "jvm.memory.max", ["area:nonheap"]),
    ("gc_pause", "jvm.gc.pause", None),
    ("gc_live_data", "jvm.gc.live.data.size", None),
    ("threads_live", "jvm.threads.live", None),
    ("threads_peak", "jvm.threads.peak", None),
    ("threads_daemon", "jvm.threads.daemon", None),
    ("http_requests", "http.server.requests", None),
    ("db_hikari_active", "hikaricp.connections.active", None),
    ("db_hikari_idle", "hikaricp.connections.idle", None),
    ("db_hikari_pending", "hikaricp.connections.pending", None),
    ("db_hikari_max", "hikaricp.connections.max", None),
    ("db_jdbc_active", "jdbc.connections.active", None),
    ("db_jdbc_idle", "jdbc.connections.idle", None),
    ("db_jdbc_max", "jdbc.connections.max", None),
    ("db_jdbc_min", "jdbc.connections.min", None),
    ("disk_free", "disk.free", None),
    ("disk_total", "disk.total", None),
    ("ecos_jdbc_query", "ecos.jdbc.query", None),
    ("ecos_rabbitmq_consume", "ecos.rabbitmq.consume", None),
    ("ecos_events_listener", "ecos.events.listener", None),
]


class ActuatorApiError(Exception):
    """Base error for Spring Boot Actuator / SBA API failures."""

    def __init__(self, message: str, status_code: int | None = None, response_body: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body


class ActuatorAuthError(ActuatorApiError):
    """Raised on 401/403 responses or missing/invalid credentials."""


class ActuatorNotFoundError(ActuatorApiError):
    """Raised on 404 responses (unknown service, instance, or disabled endpoint)."""


class ActuatorServerError(ActuatorApiError):
    """Raised on 5xx responses (except 503 health responses with valid JSON)."""


class ActuatorConnectionError(ActuatorApiError):
    """Raised when the Citeck server is unreachable."""


def _validate_url(url: str) -> None:
    """Reject URLs with unsupported schemes or link-local/multicast/reserved IPs."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ActuatorApiError(f"Invalid URL scheme: {parsed.scheme!r}")
    if not parsed.hostname:
        raise ActuatorApiError("URL must contain a hostname")
    try:
        ip = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        return
    if ip.is_link_local or ip.is_multicast or ip.is_reserved:
        raise ActuatorApiError(f"Blocked host: {parsed.hostname}")


def _validate_segment(value: str, label: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned or ".." in cleaned or not _SAFE_SEGMENT_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid {label} {value!r}: allowed characters are letters, digits, '.', '_' and '-'."
        )
    return cleaned


def _validate_logger_name(logger_name: str) -> str:
    cleaned = (logger_name or "").strip()
    if not cleaned or ".." in cleaned or not _SAFE_LOGGER_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid logger_name {logger_name!r}.")
    return cleaned


def _validate_property_name(property_name: str) -> str:
    cleaned = (property_name or "").strip()
    if not cleaned or ".." in cleaned or not _SAFE_PROPERTY_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid property_name {property_name!r}.")
    return cleaned


def _compile_search(pattern: str | None) -> re.Pattern[str] | None:
    if not pattern or not pattern.strip():
        return None
    text = pattern.strip()
    try:
        return re.compile(text, re.IGNORECASE)
    except re.error:
        return re.compile(re.escape(text), re.IGNORECASE)


def resolve_actuator_profile(
    profile: str | None = None,
    config_dir: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Resolve credentials profile for actuator calls and enforce server guards."""
    try:
        resolved = profile or config.get_active_profile(config_dir)
        creds = config.get_credentials(resolved, config_dir)
    except config.ConfigError as e:
        raise ActuatorApiError(str(e)) from e

    if creds is None:
        raise ActuatorApiError(
            f"No credentials found for profile '{resolved}'. "
            "Run the citeck-auth skill to configure."
        )

    base_url = creds["url"].rstrip("/")
    _validate_url(base_url)
    try:
        guards.check_server_allowed(base_url)
    except guards.GuardError as e:
        raise ActuatorApiError(str(e)) from e
    return resolved, creds


def _get_auth(profile: str, config_dir: str | None) -> str:
    try:
        return auth.get_auth_header(profile=profile, config_dir=config_dir)
    except auth.AuthError as e:
        raise ActuatorAuthError(str(e)) from e
    except config.ConfigError as e:
        raise ActuatorApiError(str(e)) from e


def _http_request(
    url: str,
    auth_header: str,
    *,
    method: str = "GET",
    accept: str = ACTUATOR_JSON_ACCEPT,
    extra_headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    accept_503_json: bool = False,
    max_bytes: int | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Perform an authenticated HTTP request without leaking credentials."""
    headers: dict[str, str] = {
        "Authorization": auth_header,
        "Accept": accept,
    }
    if extra_headers:
        headers.update(extra_headers)

    data: bytes | None = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            raw = resp.read(max_bytes + 1) if max_bytes is not None else resp.read()
            return resp.status, resp_headers, raw
    except urllib.error.HTTPError as e:
        raw_err = e.read(65536)
        text_err = raw_err.decode("utf-8", errors="replace")
        resp_headers = {k.lower(): v for k, v in (e.headers.items() if e.headers else [])}
        if accept_503_json and e.code == 503 and raw_err.strip().startswith(b"{"):
            return 503, resp_headers, raw_err
        if e.code in (401, 403):
            raise ActuatorAuthError(
                f"Authentication/authorization failed: HTTP {e.code} {e.reason}. "
                "Actuator endpoints require ADMIN or SYSTEM authority (or a fresh login).",
                status_code=e.code,
                response_body=text_err[:500],
            ) from e
        if e.code == 404:
            raise ActuatorNotFoundError(
                f"Not found: HTTP 404 for {urllib.parse.urlparse(url).path}",
                status_code=404,
                response_body=text_err[:500],
            ) from e
        if e.code == 416:
            raise ActuatorApiError(
                "HTTP 416 Range Not Satisfiable",
                status_code=416,
                response_body=text_err[:200],
            ) from e
        if e.code >= 500:
            raise ActuatorServerError(
                f"Server error: HTTP {e.code} {e.reason}",
                status_code=e.code,
                response_body=text_err[:500],
            ) from e
        raise ActuatorApiError(
            f"HTTP {e.code} {e.reason}",
            status_code=e.code,
            response_body=text_err[:500],
        ) from e
    except (urllib.error.URLError, OSError) as e:
        raise ActuatorConnectionError(f"Cannot connect to Citeck: {e}") from e


def _http_json(
    url: str,
    auth_header: str,
    *,
    method: str = "GET",
    accept: str = ACTUATOR_JSON_ACCEPT,
    json_body: dict[str, Any] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    accept_503_json: bool = False,
) -> tuple[int, Any]:
    status, _, raw = _http_request(
        url,
        auth_header,
        method=method,
        accept=accept,
        json_body=json_body,
        timeout=timeout,
        accept_503_json=accept_503_json,
    )
    if not raw or not raw.strip():
        return status, None
    try:
        return status, json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as e:
        snippet = raw[:200].decode("utf-8", errors="replace")
        raise ActuatorApiError(f"Invalid JSON from actuator ({snippet!r}): {e}") from e


def _normalize_app_entry(app: dict[str, Any]) -> dict[str, Any]:
    instances = []
    for inst in app.get("instances") or []:
        reg = inst.get("registration") or {}
        endpoints = sorted({ep.get("id") for ep in (inst.get("endpoints") or []) if ep.get("id")})
        instances.append({
            "id": inst.get("id"),
            "status": (inst.get("statusInfo") or {}).get("status", "UNKNOWN"),
            "management_url": reg.get("managementUrl"),
            "service_url": reg.get("serviceUrl"),
            "has_logfile": "logfile" in endpoints,
            "endpoints": endpoints,
        })
    return {
        "name": app.get("name"),
        "status": app.get("status", "UNKNOWN"),
        "build_version": app.get("buildVersion"),
        "instance_count": len(instances),
        "has_logfile": any(i["has_logfile"] for i in instances),
        "instances": instances,
    }


def _fetch_sba_applications(base_url: str, auth_header: str, timeout: int = DEFAULT_TIMEOUT) -> list[dict[str, Any]]:
    url = base_url + SBA_APPLICATIONS_PATH
    _, data = _http_json(url, auth_header, accept="application/json", timeout=timeout)
    if not isinstance(data, list):
        raise ActuatorApiError(f"Unexpected SBA applications response: expected list, got {type(data).__name__}")
    apps = [_normalize_app_entry(item) for item in data if isinstance(item, dict)]
    apps.sort(key=lambda a: (a.get("name") or "").lower())
    return apps


def list_applications(
    profile: str | None = None,
    config_dir: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """List all registered microservices and their instances via Spring Boot Admin."""
    resolved, creds = resolve_actuator_profile(profile, config_dir)
    base_url = creds["url"].rstrip("/")
    auth_header = _get_auth(resolved, config_dir)
    apps = _fetch_sba_applications(base_url, auth_header, timeout=timeout)
    return {
        "profile": resolved,
        "server": base_url,
        "count": len(apps),
        "applications": apps,
    }


def _direct_actuator_base(base_url: str, service: str) -> str:
    if service.lower() == "gateway":
        return f"{base_url}/gateway/management"
    return f"{base_url}/gateway/{urllib.parse.quote(service, safe='')}/management"


def _sba_actuator_base(base_url: str, instance_id: str) -> str:
    return f"{base_url}{SBA_INSTANCES_PATH}/{urllib.parse.quote(instance_id, safe='')}/actuator"


def _resolve_targets(
    base_url: str,
    auth_header: str,
    *,
    service: str | None = None,
    instance_id: str | None = None,
    all_instances: bool = False,
    timeout: int = DEFAULT_TIMEOUT,
) -> list[dict[str, Any]]:
    """Resolve one or more actuator base URLs for a service or instance_id.

    Prefers Spring Boot Admin (/gateway/eapps/admin/instances/{id}/actuator) so
    multi-replica services can be targeted deterministically. Falls back to
    /gateway/{service}/management if SBA is unavailable or does not list the service.
    """
    if instance_id is not None and instance_id.strip():
        iid = _validate_segment(instance_id, "instance_id")
        return [{
            "service": service.strip() if service else None,
            "instance_id": iid,
            "route": "sba",
            "actuator_base": _sba_actuator_base(base_url, iid),
            "total_instances": None,
            "endpoints": None,
        }]

    if not service or not service.strip():
        raise ValueError("Either 'service' or 'instance_id' must be provided.")

    svc = _validate_segment(service, "service")
    sba_apps: list[dict[str, Any]] | None = None
    try:
        sba_apps = _fetch_sba_applications(base_url, auth_header, timeout=timeout)
    except ActuatorAuthError:
        raise
    except ActuatorApiError:
        sba_apps = None

    if sba_apps is not None:
        matched = next((a for a in sba_apps if (a.get("name") or "").lower() == svc.lower()), None)
        if matched and matched["instances"]:
            instances = matched["instances"]
            up_instances = [i for i in instances if i.get("status") == "UP"]
            selected = (up_instances or instances) if all_instances else [(up_instances or instances)[0]]
            return [
                {
                    "service": matched["name"],
                    "instance_id": inst["id"],
                    "route": "sba",
                    "actuator_base": _sba_actuator_base(base_url, inst["id"]),
                    "total_instances": len(instances),
                    "endpoints": inst["endpoints"],
                }
                for inst in selected
            ]

    # Fallback: direct gateway routing (/gateway/{service}/management)
    return [{
        "service": svc,
        "instance_id": None,
        "route": "gateway-direct",
        "actuator_base": _direct_actuator_base(base_url, svc),
        "total_instances": None,
        "endpoints": None,
        "available_services": [a["name"] for a in sba_apps] if sba_apps is not None else None,
    }]


def _unwrap_sba_health(data: Any) -> Any:
    """Normalize SBA v2/v3 wrapped health payloads into standard Spring Boot v3 shape."""
    if not isinstance(data, dict):
        return data
    # Direct Spring Boot 3 shape already has top-level "components"
    if "components" in data:
        return data
    details = data.get("details")
    if isinstance(details, dict) and "components" in details:
        raw_components = details["components"]
        if isinstance(raw_components, dict) and "details" in raw_components and len(raw_components) == 1:
            raw_components = raw_components["details"]
        normalized_components: dict[str, Any] = {}
        if isinstance(raw_components, dict):
            for name, comp in raw_components.items():
                if isinstance(comp, dict):
                    comp_out = dict(comp)
                    comp_details = comp_out.get("details")
                    if isinstance(comp_details, dict) and "details" in comp_details and len(comp_details) == 1:
                        comp_out["details"] = comp_details["details"]
                    normalized_components[name] = comp_out
                else:
                    normalized_components[name] = comp
        out: dict[str, Any] = {"status": data.get("status", "UNKNOWN")}
        if "groups" in details:
            out["groups"] = details["groups"]
        out["components"] = normalized_components
        return out
    return data


def _raise_not_found_with_hint(
    err: ActuatorNotFoundError,
    target: dict[str, Any],
    endpoint_label: str,
) -> None:
    avail = target.get("available_services")
    hint = f" Available services: {', '.join(avail)}." if avail else ""
    svc = target.get("service") or target.get("instance_id")
    raise ActuatorNotFoundError(
        f"Endpoint '{endpoint_label}' not found for '{svc}'.{hint}",
        status_code=404,
        response_body=err.response_body,
    ) from err


def _extract_unhealthy_components(
    health: Any,
    prefix: str = "",
    include_unknown: bool = False,
) -> list[dict[str, Any]]:
    """Collect components whose status is not UP (ignoring UNKNOWN when overall health is UP)."""
    unhealthy: list[dict[str, Any]] = []
    if not isinstance(health, dict):
        return unhealthy
    components = health.get("components")
    if not isinstance(components, dict):
        return unhealthy
    for name, comp in components.items():
        full_name = f"{prefix}.{name}" if prefix else name
        if not isinstance(comp, dict):
            continue
        status = comp.get("status", "UNKNOWN")
        is_bad = status != "UP" and (include_unknown or status != "UNKNOWN")
        if is_bad:
            entry: dict[str, Any] = {"component": full_name, "status": status}
            if "details" in comp:
                entry["details"] = comp["details"]
            unhealthy.append(entry)
        if "components" in comp:
            unhealthy.extend(
                _extract_unhealthy_components(comp, prefix=full_name, include_unknown=include_unknown)
            )
    return unhealthy


def get_health(
    service: str | None = None,
    instance_id: str | None = None,
    profile: str | None = None,
    config_dir: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Get detailed health + build/git info for one service, or stand-wide summary."""
    resolved, creds = resolve_actuator_profile(profile, config_dir)
    base_url = creds["url"].rstrip("/")
    auth_header = _get_auth(resolved, config_dir)

    if not service and not instance_id:
        apps = _fetch_sba_applications(base_url, auth_header, timeout=timeout)
        summary = [
            {
                "name": a["name"],
                "status": a["status"],
                "build_version": a["build_version"],
                "instances": a["instance_count"],
                "has_logfile": a["has_logfile"],
            }
            for a in apps
        ]
        unhealthy_apps = [a for a in summary if a["status"] != "UP"]
        return {
            "profile": resolved,
            "server": base_url,
            "scope": "stand",
            "overall_status": "UP" if summary and not unhealthy_apps else ("DEGRADED" if unhealthy_apps else "UNKNOWN"),
            "total_services": len(summary),
            "up_services": len(summary) - len(unhealthy_apps),
            "unhealthy_services": unhealthy_apps,
            "services": summary,
        }

    target = _resolve_targets(
        base_url, auth_header, service=service, instance_id=instance_id, timeout=timeout
    )[0]
    act_base = target["actuator_base"]

    try:
        health_http_status, raw_health = _http_json(
            f"{act_base}/health", auth_header, timeout=timeout, accept_503_json=True
        )
    except ActuatorNotFoundError as e:
        _raise_not_found_with_hint(e, target, "health")

    health = _unwrap_sba_health(raw_health)
    overall_status = health.get("status", "UNKNOWN") if isinstance(health, dict) else "UNKNOWN"
    info: Any = None
    try:
        _, info = _http_json(f"{act_base}/info", auth_header, timeout=timeout)
    except ActuatorApiError:
        info = None

    return {
        "profile": resolved,
        "server": base_url,
        "service": target["service"],
        "instance_id": target["instance_id"],
        "route": target["route"],
        "total_instances": target["total_instances"],
        "http_status": health_http_status,
        "status": overall_status,
        "unhealthy_components": _extract_unhealthy_components(
            health, include_unknown=(overall_status != "UP")
        ),
        "health": health,
        "info": info,
    }


def _format_uptime(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    total = max(0, round(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours or parts:
        parts.append(f"{hours}h")
    if minutes or parts:
        parts.append(f"{minutes}m")
    parts.append(f"{secs}s")
    return " ".join(parts)


def _metric_stats(payload: dict[str, Any] | None) -> dict[str, float]:
    if not isinstance(payload, dict):
        return {}
    out: dict[str, float] = {}
    for m in payload.get("measurements") or []:
        stat = m.get("statistic")
        val = m.get("value")
        if stat and isinstance(val, (int, float)):
            out[stat] = float(val)
    return out


def _fetch_single_metric(
    act_base: str,
    auth_header: str,
    metric_name: str,
    tags: list[str] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    safe_name = _validate_segment(metric_name, "metric_name")
    url = f"{act_base}/metrics/{urllib.parse.quote(safe_name, safe='')}"
    if tags:
        query = urllib.parse.urlencode([("tag", t) for t in tags if t])
        if query:
            url = f"{url}?{query}"
    _, data = _http_json(url, auth_header, timeout=timeout)
    if not isinstance(data, dict):
        raise ActuatorApiError(f"Unexpected metric response for '{metric_name}'.")
    return data


def get_metrics(
    service: str | None = None,
    metric_name: str | None = None,
    tag: str | None = None,
    search: str | None = None,
    instance_id: str | None = None,
    profile: str | None = None,
    config_dir: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Fetch a curated load/resource snapshot, list metric names, or query one metric."""
    resolved, creds = resolve_actuator_profile(profile, config_dir)
    base_url = creds["url"].rstrip("/")
    auth_header = _get_auth(resolved, config_dir)
    target = _resolve_targets(
        base_url, auth_header, service=service, instance_id=instance_id, timeout=timeout
    )[0]
    act_base = target["actuator_base"]
    common = {
        "profile": resolved,
        "server": base_url,
        "service": target["service"],
        "instance_id": target["instance_id"],
        "route": target["route"],
        "total_instances": target["total_instances"],
    }

    # Mode 1: list / search available metric names
    if (metric_name and metric_name.strip().lower() in ("list", "*")) or (not metric_name and search):
        try:
            _, listing = _http_json(f"{act_base}/metrics", auth_header, timeout=timeout)
        except ActuatorNotFoundError as e:
            _raise_not_found_with_hint(e, target, "metrics")
        names = sorted((listing or {}).get("names") or [])
        pat = _compile_search(search)
        if pat:
            names = [n for n in names if pat.search(n)]
        return {
            **common,
            "mode": "list",
            "count": len(names),
            "names": names,
        }

    # Mode 2: query a specific metric
    if metric_name and metric_name.strip():
        tags = [t.strip() for t in tag.split(",") if t.strip()] if tag else None
        try:
            metric = _fetch_single_metric(act_base, auth_header, metric_name.strip(), tags=tags, timeout=timeout)
        except ActuatorNotFoundError as e:
            _raise_not_found_with_hint(e, target, f"metrics/{metric_name.strip()}")
        return {
            **common,
            "mode": "metric",
            "metric": metric,
        }

    # Mode 3: curated service load & resource snapshot
    try:
        _, listing = _http_json(f"{act_base}/metrics", auth_header, timeout=timeout)
    except ActuatorNotFoundError as e:
        _raise_not_found_with_hint(e, target, "metrics")
    available = set((listing or {}).get("names") or [])

    to_fetch = [(key, name, tags) for key, name, tags in _SNAPSHOT_METRIC_SPECS if name in available]
    fetched: dict[str, dict[str, Any]] = {}

    if to_fetch:
        with ThreadPoolExecutor(max_workers=min(6, len(to_fetch))) as pool:
            futures = {
                pool.submit(_fetch_single_metric, act_base, auth_header, name, tags, timeout): key
                for key, name, tags in to_fetch
            }
            for fut in as_completed(futures):
                key = futures[fut]
                try:
                    fetched[key] = fut.result()
                except ActuatorApiError:
                    pass

    def _val(key: str, stat: str = "VALUE") -> float | None:
        return _metric_stats(fetched.get(key)).get(stat)

    mb = 1024 * 1024
    gb = 1024 * 1024 * 1024

    heap_used = _val("heap_used")
    heap_max = _val("heap_max")
    heap_committed = _val("heap_committed")
    nonheap_used = _val("nonheap_used")
    cpu_proc = _val("cpu_process")
    cpu_sys = _val("cpu_system")
    uptime = _val("uptime")
    disk_free = _val("disk_free")
    disk_total = _val("disk_total")

    snapshot: dict[str, Any] = {
        "uptime_seconds": round(uptime, 1) if uptime is not None else None,
        "uptime_human": _format_uptime(uptime),
        "cpu": {
            "count": int(_val("cpu_count")) if _val("cpu_count") is not None else None,
            "process_pct": round(cpu_proc * 100, 2) if cpu_proc is not None and cpu_proc >= 0 else None,
            "system_pct": round(cpu_sys * 100, 2) if cpu_sys is not None and cpu_sys >= 0 else None,
            "load_average_1m": round(_val("load_1m"), 2) if _val("load_1m") is not None and _val("load_1m") >= 0 else None,
        },
        "memory_mb": {
            "heap_used": round(heap_used / mb, 1) if heap_used is not None else None,
            "heap_committed": round(heap_committed / mb, 1) if heap_committed is not None else None,
            "heap_max": round(heap_max / mb, 1) if heap_max is not None and heap_max > 0 else None,
            "heap_usage_pct": (
                round(heap_used / heap_max * 100, 1)
                if heap_used is not None and heap_max is not None and heap_max > 0
                else None
            ),
            "nonheap_used": round(nonheap_used / mb, 1) if nonheap_used is not None else None,
        },
        "threads": {
            "live": int(_val("threads_live")) if _val("threads_live") is not None else None,
            "peak": int(_val("threads_peak")) if _val("threads_peak") is not None else None,
            "daemon": int(_val("threads_daemon")) if _val("threads_daemon") is not None else None,
        },
    }

    gc_stats = _metric_stats(fetched.get("gc_pause"))
    if gc_stats or _val("gc_live_data") is not None:
        gc_count = gc_stats.get("COUNT")
        gc_total = gc_stats.get("TOTAL_TIME")
        gc_max = gc_stats.get("MAX")
        snapshot["gc"] = {
            "pause_count": int(gc_count) if gc_count is not None else None,
            "pause_total_sec": round(gc_total, 3) if gc_total is not None else None,
            "pause_max_ms": round(gc_max * 1000, 2) if gc_max is not None else None,
            "live_data_mb": round(_val("gc_live_data") / mb, 1) if _val("gc_live_data") is not None else None,
        }

    http_stats = _metric_stats(fetched.get("http_requests"))
    if http_stats:
        cnt = http_stats.get("COUNT")
        tot = http_stats.get("TOTAL_TIME")
        mx = http_stats.get("MAX")
        snapshot["http_server_requests"] = {
            "count": int(cnt) if cnt is not None else None,
            "total_time_sec": round(tot, 3) if tot is not None else None,
            "avg_ms": round((tot / cnt) * 1000, 2) if cnt and tot is not None else None,
            "max_ms": round(mx * 1000, 2) if mx is not None else None,
        }

    if any(k in fetched for k in ("db_hikari_active", "db_hikari_idle", "db_hikari_pending", "db_hikari_max")):
        snapshot["db_pool"] = {
            "source": "hikaricp",
            "active": int(_val("db_hikari_active")) if _val("db_hikari_active") is not None else None,
            "idle": int(_val("db_hikari_idle")) if _val("db_hikari_idle") is not None else None,
            "pending": int(_val("db_hikari_pending")) if _val("db_hikari_pending") is not None else None,
            "max": int(_val("db_hikari_max")) if _val("db_hikari_max") is not None else None,
        }
    elif any(k in fetched for k in ("db_jdbc_active", "db_jdbc_idle", "db_jdbc_max", "db_jdbc_min")):
        snapshot["db_pool"] = {
            "source": "jdbc",
            "active": int(_val("db_jdbc_active")) if _val("db_jdbc_active") is not None else None,
            "idle": int(_val("db_jdbc_idle")) if _val("db_jdbc_idle") is not None else None,
            "min": int(_val("db_jdbc_min")) if _val("db_jdbc_min") is not None else None,
            "max": int(_val("db_jdbc_max")) if _val("db_jdbc_max") is not None else None,
        }

    if disk_free is not None or disk_total is not None:
        snapshot["disk_gb"] = {
            "free": round(disk_free / gb, 2) if disk_free is not None else None,
            "total": round(disk_total / gb, 2) if disk_total is not None else None,
            "free_pct": (
                round(disk_free / disk_total * 100, 1)
                if disk_free is not None and disk_total is not None and disk_total > 0
                else None
            ),
        }

    ecos_metrics: dict[str, Any] = {}
    for key in ("ecos_jdbc_query", "ecos_rabbitmq_consume", "ecos_events_listener"):
        stats = _metric_stats(fetched.get(key))
        if stats:
            cnt = stats.get("COUNT")
            tot = stats.get("TOTAL_TIME")
            mx = stats.get("MAX")
            ecos_metrics[key] = {
                "count": int(cnt) if cnt is not None else None,
                "avg_ms": round((tot / cnt) * 1000, 2) if cnt and tot is not None else None,
                "max_ms": round(mx * 1000, 2) if mx is not None else None,
            }
    if ecos_metrics:
        snapshot["ecos"] = ecos_metrics

    return {
        **common,
        "mode": "snapshot",
        "available_metrics_count": len(available),
        "snapshot": snapshot,
    }


def _detect_all_masked(property_sources: list[dict[str, Any]]) -> bool:
    """Return True when every non-null property value is masked as '******'."""
    seen_non_null = 0
    for src in property_sources:
        props = src.get("properties") or {}
        for entry in props.values():
            if isinstance(entry, dict):
                val = entry.get("value")
                if val is not None:
                    seen_non_null += 1
                    if val != "******":
                        return False
    return seen_non_null > 0


def _flatten_configprops(
    data: dict[str, Any],
    pattern: re.Pattern[str] | None,
    max_beans: int = 50,
    max_props_per_bean: int = 100,
) -> tuple[list[dict[str, Any]], int, bool]:
    """Flatten Spring Boot /configprops contexts into a filterable list of beans."""
    contexts = data.get("contexts") or {}
    results: list[dict[str, Any]] = []
    total_matching = 0
    truncated = False

    for ctx_name, ctx_val in contexts.items():
        beans = (ctx_val or {}).get("beans") or {}
        for bean_name, bean_val in beans.items():
            if not isinstance(bean_val, dict):
                continue
            prefix = bean_val.get("prefix") or ""
            props = bean_val.get("properties") or {}
            if pattern:
                bean_matches = bool(pattern.search(prefix) or pattern.search(bean_name))
                if not bean_matches:
                    matched_props = {
                        k: v for k, v in props.items()
                        if pattern.search(k) or pattern.search(f"{prefix}.{k}")
                    }
                    if not matched_props:
                        continue
                    props_to_emit = matched_props
                else:
                    props_to_emit = props
            else:
                props_to_emit = props

            total_matching += 1
            if len(results) >= max_beans:
                truncated = True
                continue

            prop_items = list(props_to_emit.items())
            props_truncated = len(prop_items) > max_props_per_bean
            results.append({
                "context": ctx_name,
                "bean": bean_name,
                "prefix": prefix,
                "properties": dict(prop_items[:max_props_per_bean]),
                **({"properties_truncated": True, "total_properties": len(prop_items)} if props_truncated else {}),
            })

    return results, total_matching, truncated


def get_env(
    service: str | None = None,
    property_name: str | None = None,
    search: str | None = None,
    source: str = "env",
    max_results: int = 150,
    instance_id: str | None = None,
    profile: str | None = None,
    config_dir: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Read Spring Boot /env or /configprops with safe filtering and masking hints."""
    src_kind = (source or "env").strip().lower()
    if src_kind not in ("env", "configprops"):
        raise ValueError("source must be 'env' or 'configprops'.")

    resolved, creds = resolve_actuator_profile(profile, config_dir)
    base_url = creds["url"].rstrip("/")
    auth_header = _get_auth(resolved, config_dir)
    target = _resolve_targets(
        base_url, auth_header, service=service, instance_id=instance_id, timeout=timeout
    )[0]
    act_base = target["actuator_base"]
    common = {
        "profile": resolved,
        "server": base_url,
        "service": target["service"],
        "instance_id": target["instance_id"],
        "route": target["route"],
        "total_instances": target["total_instances"],
        "source": src_kind,
    }

    if src_kind == "configprops":
        url = f"{act_base}/configprops"
        if property_name and property_name.strip():
            prefix = _validate_property_name(property_name)
            url = f"{url}/{urllib.parse.quote(prefix, safe='')}"
        _, data = _http_json(url, auth_header, timeout=timeout)
        if not isinstance(data, dict):
            raise ActuatorApiError("Unexpected /configprops response.")
        pat = _compile_search(search)
        beans, total_matching, truncated = _flatten_configprops(
            data, pat, max_beans=min(max(1, max_results), 100)
        )
        return {
            **common,
            "total_matching_beans": total_matching,
            "returned_beans": len(beans),
            "truncated": truncated,
            "beans": beans,
        }

    # source == "env"
    if property_name and property_name.strip():
        prop = _validate_property_name(property_name)
        url = f"{act_base}/env/{urllib.parse.quote(prop, safe='')}"
        _, data = _http_json(url, auth_header, timeout=timeout)
        if not isinstance(data, dict):
            raise ActuatorApiError("Unexpected /env/{property} response.")
        prop_info = data.get("property")
        matching_sources = []
        for ps in data.get("propertySources") or []:
            if ps.get("property") is not None:
                matching_sources.append({
                    "name": ps.get("name"),
                    "value": ps["property"].get("value"),
                    "origin": ps["property"].get("origin"),
                })
        result: dict[str, Any] = {
            **common,
            "property_name": prop,
            "found": prop_info is not None,
            "property": prop_info,
            "active_profiles": data.get("activeProfiles") or [],
            "default_profiles": data.get("defaultProfiles") or [],
            "matching_sources": matching_sources,
        }
        if isinstance(prop_info, dict) and prop_info.get("value") == "******":
            result["masked_hint"] = (
                "Value is masked ('******'). Either the property is treated as a secret by "
                "EcosActuatorSanitizingFunction or this service runs an older ecos-webapp-lib-spring "
                "without show-values: when-authorized."
            )
        return result

    _, data = _http_json(f"{act_base}/env", auth_header, timeout=timeout)
    if not isinstance(data, dict):
        raise ActuatorApiError("Unexpected /env response.")
    sources = data.get("propertySources") or []
    all_masked = _detect_all_masked(sources)
    active_profiles = data.get("activeProfiles") or []
    default_profiles = data.get("defaultProfiles") or []

    pat = _compile_search(search)
    if pat:
        # Preserve Spring Boot precedence: first property source wins.
        effective: dict[str, dict[str, Any]] = {}
        for ps in sources:
            ps_name = ps.get("name", "")
            for key, entry in (ps.get("properties") or {}).items():
                if not pat.search(key):
                    continue
                val = entry.get("value") if isinstance(entry, dict) else entry
                origin = entry.get("origin") if isinstance(entry, dict) else None
                if key not in effective:
                    effective[key] = {
                        "key": key,
                        "value": val,
                        "source": ps_name,
                        **({"origin": origin} if origin else {}),
                        "overridden_sources": [],
                    }
                else:
                    effective[key]["overridden_sources"].append({"source": ps_name, "value": val})

        matched_list = list(effective.values())
        cap = min(max(1, max_results), 500)
        truncated = len(matched_list) > cap
        trimmed = matched_list[:cap]
        for item in trimmed:
            if not item["overridden_sources"]:
                del item["overridden_sources"]

        out: dict[str, Any] = {
            **common,
            "active_profiles": active_profiles,
            "default_profiles": default_profiles,
            "all_values_masked": all_masked,
            "total_matches": len(matched_list),
            "returned_matches": len(trimmed),
            "truncated": truncated,
            "properties": trimmed,
        }
    else:
        source_summary = [
            {"name": ps.get("name"), "property_count": len(ps.get("properties") or {})}
            for ps in sources
        ]
        out = {
            **common,
            "active_profiles": active_profiles,
            "default_profiles": default_profiles,
            "all_values_masked": all_masked,
            "property_sources_count": len(source_summary),
            "property_sources": source_summary,
            "hint": "Pass property_name (exact lookup) or search (substring/regex) to inspect specific properties.",
        }

    if all_masked:
        out["values_masked_hint"] = (
            "All values in /env are masked ('******'). This service likely uses an older "
            "ecos-webapp-lib-spring before COREDEV-797 (show-values: when-authorized + "
            "EcosActuatorSanitizingFunction)."
        )
    return out


def _group_log_entries(lines: list[str]) -> list[list[str]]:
    """Group timestamped log header lines together with their stack-trace/continuation lines."""
    entries: list[list[str]] = []
    for line in lines:
        if _LOG_ENTRY_START_RE.match(line) or not entries:
            entries.append([line])
        else:
            entries[-1].append(line)
    return entries


def get_logfile(
    service: str | None = None,
    tail_kb: int = 64,
    grep: str | None = None,
    max_lines: int = 200,
    instance_id: str | None = None,
    profile: str | None = None,
    config_dir: str | None = None,
    timeout: int = LOGFILE_TIMEOUT,
) -> dict[str, Any]:
    """Read the tail of /actuator/logfile via HTTP Range with stack-trace-aware grep."""
    clamped_kb = max(1, min(int(tail_kb), MAX_LOGFILE_TAIL_KB))
    clamped_lines = max(1, min(int(max_lines), 1000))
    byte_window = clamped_kb * 1024

    resolved, creds = resolve_actuator_profile(profile, config_dir)
    base_url = creds["url"].rstrip("/")
    auth_header = _get_auth(resolved, config_dir)
    target = _resolve_targets(
        base_url, auth_header, service=service, instance_id=instance_id, timeout=timeout
    )[0]
    act_base = target["actuator_base"]
    url = f"{act_base}/logfile"

    try:
        status, headers, raw = _http_request(
            url,
            auth_header,
            accept=ACTUATOR_TEXT_ACCEPT,
            extra_headers={"Range": f"bytes=-{byte_window}"},
            timeout=timeout,
            max_bytes=MAX_LOGFILE_FALLBACK_BYTES,
        )
    except ActuatorApiError as e:
        if e.status_code == 416:
            # File is empty or smaller than requested suffix range; retry full read.
            status, headers, raw = _http_request(
                url,
                auth_header,
                accept=ACTUATOR_TEXT_ACCEPT,
                timeout=timeout,
                max_bytes=MAX_LOGFILE_FALLBACK_BYTES,
            )
        elif e.status_code == 404:
            raise ActuatorNotFoundError(
                f"Logfile endpoint is not available for '{target['service'] or target['instance_id']}' (HTTP 404). "
                "Enable the 'admin_logs' Spring profile (SPRING_PROFILES_ACTIVE) to write "
                "${java.io.tmpdir}/spring.log and expose /management/logfile.",
                status_code=404,
                response_body=e.response_body,
            ) from e
        else:
            raise

    content_range = headers.get("content-range")
    total_bytes: int | None = None
    partial_start = 0
    if content_range:
        m = re.match(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", content_range)
        if m:
            partial_start = int(m.group(1))
            if m.group(3).isdigit():
                total_bytes = int(m.group(3))

    fallback_capped = False
    if status == 200:
        if len(raw) > MAX_LOGFILE_FALLBACK_BYTES:
            raw = raw[-byte_window:]
            partial_start = 1
            fallback_capped = True
        elif len(raw) > byte_window:
            total_bytes = len(raw)
            raw = raw[-byte_window:]
            partial_start = 1
        else:
            total_bytes = len(raw)

    text = _ANSI_ESCAPE_RE.sub("", raw.decode("utf-8", errors="replace"))
    lines = text.splitlines()
    # Drop potentially truncated leading line when we started mid-file.
    if partial_start > 0 and len(lines) > 1:
        lines = lines[1:]

    total_lines_in_tail = len(lines)
    matched_entries: int | None = None
    pat = _compile_search(grep)
    if pat:
        entries = _group_log_entries(lines)
        matched = [entry for entry in entries if any(pat.search(line) for line in entry)]
        matched_entries = len(matched)
        lines = [line for entry in matched for line in entry]

    truncated_lines = len(lines) > clamped_lines
    if truncated_lines:
        lines = lines[-clamped_lines:]

    result: dict[str, Any] = {
        "profile": resolved,
        "server": base_url,
        "service": target["service"],
        "instance_id": target["instance_id"],
        "route": target["route"],
        "total_instances": target["total_instances"],
        "http_status": status,
        "tail_kb": clamped_kb,
        "returned_bytes": len(raw),
        "total_bytes": total_bytes,
        "content_range": content_range,
        "total_lines_in_tail": total_lines_in_tail,
        "returned_lines": len(lines),
        "truncated": truncated_lines or fallback_capped,
        "content": "\n".join(lines),
    }
    if fallback_capped:
        result["warning"] = (
            "Server ignored HTTP Range header and the logfile exceeded the 2 MiB safety cap; "
            "returned lines are sliced from the first 2 MiB rather than the latest tail."
        )
    if grep:
        result["grep"] = grep
        result["matched_entries"] = matched_entries
    return result


def get_loggers(
    service: str | None = None,
    logger_name: str | None = None,
    search: str | None = None,
    only_configured: bool = False,
    max_results: int = 200,
    instance_id: str | None = None,
    profile: str | None = None,
    config_dir: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Read logger levels for a service/instance."""
    resolved, creds = resolve_actuator_profile(profile, config_dir)
    base_url = creds["url"].rstrip("/")
    auth_header = _get_auth(resolved, config_dir)
    target = _resolve_targets(
        base_url, auth_header, service=service, instance_id=instance_id, timeout=timeout
    )[0]
    act_base = target["actuator_base"]
    common = {
        "profile": resolved,
        "server": base_url,
        "service": target["service"],
        "instance_id": target["instance_id"],
        "route": target["route"],
        "total_instances": target["total_instances"],
    }

    if logger_name and logger_name.strip():
        lname = _validate_logger_name(logger_name)
        _, data = _http_json(
            f"{act_base}/loggers/{urllib.parse.quote(lname, safe='')}", auth_header, timeout=timeout
        )
        return {
            **common,
            "logger": lname,
            "configured_level": (data or {}).get("configuredLevel") if isinstance(data, dict) else None,
            "effective_level": (data or {}).get("effectiveLevel") if isinstance(data, dict) else None,
        }

    _, data = _http_json(f"{act_base}/loggers", auth_header, timeout=timeout)
    if not isinstance(data, dict):
        raise ActuatorApiError("Unexpected /loggers response.")
    levels = data.get("levels") or []
    all_loggers = data.get("loggers") or {}
    pat = _compile_search(search)

    filtered: list[tuple[str, dict[str, Any]]] = []
    for name, info in all_loggers.items():
        if not isinstance(info, dict):
            continue
        if only_configured and info.get("configuredLevel") is None:
            continue
        if pat and not pat.search(name):
            continue
        filtered.append((name, {
            "configuredLevel": info.get("configuredLevel"),
            "effectiveLevel": info.get("effectiveLevel"),
        }))

    filtered.sort(key=lambda kv: (0 if kv[0] == "ROOT" else 1, kv[0]))
    cap = min(max(1, max_results), 500)
    truncated = len(filtered) > cap
    return {
        **common,
        "levels": levels,
        "total_loggers": len(all_loggers),
        "matching_loggers": len(filtered),
        "returned_loggers": min(len(filtered), cap),
        "truncated": truncated,
        "loggers": dict(filtered[:cap]),
    }


def _normalize_log_level(level: str | None) -> str | None:
    if level is None:
        return None
    upper = level.strip().upper()
    if upper in RESET_LEVEL_ALIASES:
        return None
    if upper not in VALID_LOG_LEVELS:
        raise ValueError(
            f"Invalid log level {level!r}. Allowed: {', '.join(sorted(VALID_LOG_LEVELS))}, or RESET/null."
        )
    return upper


def set_logger_level(
    service: str | None = None,
    logger_name: str = "",
    level: str | None = None,
    instance_id: str | None = None,
    all_instances: bool = False,
    profile: str | None = None,
    config_dir: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Change (or reset) a logger level at runtime on one or all instances of a service."""
    lname = _validate_logger_name(logger_name)
    normalized_level = _normalize_log_level(level)

    resolved, creds = resolve_actuator_profile(profile, config_dir)
    base_url = creds["url"].rstrip("/")
    auth_header = _get_auth(resolved, config_dir)
    targets = _resolve_targets(
        base_url,
        auth_header,
        service=service,
        instance_id=instance_id,
        all_instances=all_instances,
        timeout=timeout,
    )

    quoted_logger = urllib.parse.quote(lname, safe="")
    results: list[dict[str, Any]] = []
    for target in targets:
        url = f"{target['actuator_base']}/loggers/{quoted_logger}"
        previous: dict[str, Any] | None = None
        try:
            _, prev_data = _http_json(url, auth_header, timeout=timeout)
            if isinstance(prev_data, dict):
                previous = {
                    "configuredLevel": prev_data.get("configuredLevel"),
                    "effectiveLevel": prev_data.get("effectiveLevel"),
                }
        except ActuatorApiError:
            previous = None

        _http_json(
            url,
            auth_header,
            method="POST",
            json_body={"configuredLevel": normalized_level},
            timeout=timeout,
        )

        current: dict[str, Any] | None = None
        try:
            _, cur_data = _http_json(url, auth_header, timeout=timeout)
            if isinstance(cur_data, dict):
                current = {
                    "configuredLevel": cur_data.get("configuredLevel"),
                    "effectiveLevel": cur_data.get("effectiveLevel"),
                }
        except ActuatorApiError:
            current = None

        results.append({
            "service": target["service"],
            "instance_id": target["instance_id"],
            "route": target["route"],
            "previous": previous,
            "current": current,
        })

    out: dict[str, Any] = {
        "profile": resolved,
        "server": base_url,
        "logger": lname,
        "requested_level": normalized_level or "RESET",
        "updated_instances": len(results),
        "results": results,
    }
    if normalized_level in ("DEBUG", "TRACE"):
        out["reminder"] = (
            f"Logger '{lname}' is now set to {normalized_level}. "
            "Remember to reset it (level='RESET') once diagnostics finish."
        )
    return out


def _format_stack_frame(frame: dict[str, Any]) -> str:
    cls = frame.get("className", "?")
    method = frame.get("methodName", "?")
    fname = frame.get("fileName")
    line = frame.get("lineNumber")
    if fname and isinstance(line, int) and line >= 0:
        return f"{cls}.{method}({fname}:{line})"
    if fname:
        return f"{cls}.{method}({fname})"
    return f"{cls}.{method}(Unknown)"


def _detect_deadlock_cycles(threads: list[dict[str, Any]]) -> list[list[str]]:
    """Detect simple thread lock cycles (A waiting on lock owned by B ... -> A)."""
    by_id = {t.get("threadId"): t for t in threads if t.get("threadId") is not None}
    visited_global: set[int] = set()
    cycles: list[list[str]] = []

    for tid, t in by_id.items():
        if tid in visited_global or t.get("lockOwnerId", -1) in (-1, None):
            continue
        path: list[int] = []
        path_idx: dict[int, int] = {}
        curr = tid
        while curr is not None and curr != -1 and curr in by_id:
            if curr in path_idx:
                cycle_ids = path[path_idx[curr]:]
                cycles.append([f"{by_id[i].get('threadName')} (#{i})" for i in cycle_ids])
                break
            if curr in visited_global:
                break
            path_idx[curr] = len(path)
            path.append(curr)
            visited_global.add(curr)
            curr = by_id[curr].get("lockOwnerId", -1)
    return cycles


def get_threaddump(
    service: str | None = None,
    state: str | None = None,
    search: str | None = None,
    max_threads: int = 30,
    max_frames: int = 25,
    instance_id: str | None = None,
    profile: str | None = None,
    config_dir: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Summarize JVM threads, highlight BLOCKED threads/deadlocks, and filter stack traces."""
    resolved, creds = resolve_actuator_profile(profile, config_dir)
    base_url = creds["url"].rstrip("/")
    auth_header = _get_auth(resolved, config_dir)
    target = _resolve_targets(
        base_url, auth_header, service=service, instance_id=instance_id, timeout=timeout
    )[0]
    _, data = _http_json(f"{target['actuator_base']}/threaddump", auth_header, timeout=timeout)
    threads = (data or {}).get("threads") if isinstance(data, dict) else None
    if not isinstance(threads, list):
        raise ActuatorApiError("Unexpected /threaddump response.")

    state_counts: dict[str, int] = {}
    for t in threads:
        st = t.get("threadState", "UNKNOWN")
        state_counts[st] = state_counts.get(st, 0) + 1

    deadlocks = _detect_deadlock_cycles(threads)

    want_state = state.strip().upper() if state and state.strip() else None
    pat = _compile_search(search)

    def _matches(t: dict[str, Any]) -> bool:
        if want_state and (t.get("threadState") or "").upper() != want_state:
            return False
        if pat:
            if pat.search(t.get("threadName") or "") or pat.search(t.get("lockName") or ""):
                return True
            for frame in t.get("stackTrace") or []:
                if pat.search(_format_stack_frame(frame)):
                    return True
            return False
        return True

    matched = [t for t in threads if _matches(t)]

    # Prioritize BLOCKED -> RUNNABLE with Citeck frames -> RUNNABLE -> rest
    def _priority(t: dict[str, Any]) -> tuple[int, int, str]:
        st = (t.get("threadState") or "").upper()
        st_rank = {"BLOCKED": 0, "RUNNABLE": 1, "WAITING": 2, "TIMED_WAITING": 3}.get(st, 4)
        has_citeck = any(
            "ru.citeck" in (f.get("className") or "")
            for f in (t.get("stackTrace") or [])
        )
        return (st_rank, 0 if has_citeck else 1, t.get("threadName") or "")

    matched.sort(key=_priority)
    cap = max(1, min(int(max_threads), 100))
    frame_cap = max(1, min(int(max_frames), 100))
    truncated = len(matched) > cap

    compact_threads = []
    for t in matched[:cap]:
        frames = t.get("stackTrace") or []
        entry: dict[str, Any] = {
            "id": t.get("threadId"),
            "name": t.get("threadName"),
            "state": t.get("threadState"),
            "daemon": t.get("daemon"),
        }
        if t.get("lockName"):
            entry["lock_name"] = t["lockName"]
        if t.get("lockOwnerName"):
            entry["lock_owner"] = f"{t['lockOwnerName']} (#{t.get('lockOwnerId')})"
        if t.get("blockedCount"):
            entry["blocked_count"] = t["blockedCount"]
        entry["stack_trace"] = [_format_stack_frame(f) for f in frames[:frame_cap]]
        if len(frames) > frame_cap:
            entry["stack_truncated_frames"] = len(frames) - frame_cap
        compact_threads.append(entry)

    return {
        "profile": resolved,
        "server": base_url,
        "service": target["service"],
        "instance_id": target["instance_id"],
        "route": target["route"],
        "total_instances": target["total_instances"],
        "total_threads": len(threads),
        "state_counts": state_counts,
        "blocked_count": state_counts.get("BLOCKED", 0),
        "deadlock_cycles": deadlocks,
        "matching_threads": len(matched),
        "returned_threads": len(compact_threads),
        "truncated": truncated,
        "threads": compact_threads,
    }


def _summarize_caches(data: dict[str, Any], pat: re.Pattern[str] | None, cap: int) -> dict[str, Any]:
    items = []
    for mgr_name, mgr in (data.get("cacheManagers") or {}).items():
        for cache_name, info in ((mgr or {}).get("caches") or {}).items():
            target_cls = (info or {}).get("target") if isinstance(info, dict) else None
            if pat and not (pat.search(cache_name) or pat.search(mgr_name) or pat.search(target_cls or "")):
                continue
            items.append({"cache_manager": mgr_name, "name": cache_name, "target": target_cls})
    items.sort(key=lambda x: (x["cache_manager"], x["name"]))
    return {
        "total": len(items),
        "returned": min(len(items), cap),
        "truncated": len(items) > cap,
        "caches": items[:cap],
    }


def _summarize_scheduledtasks(data: dict[str, Any], pat: re.Pattern[str] | None, cap: int) -> dict[str, Any]:
    tasks = []
    for kind in ("cron", "fixedDelay", "fixedRate", "custom"):
        for item in data.get(kind) or []:
            if not isinstance(item, dict):
                continue
            target = (item.get("runnable") or {}).get("target", "")
            entry = {"type": kind, "target": target}
            for field in ("expression", "interval", "initialDelay", "nextExecution", "lastExecution"):
                if field in item and item[field] is not None:
                    entry[field] = item[field]
            if pat and not pat.search(json.dumps(entry, ensure_ascii=False)):
                continue
            tasks.append(entry)
    return {
        "total": len(tasks),
        "returned": min(len(tasks), cap),
        "truncated": len(tasks) > cap,
        "tasks": tasks[:cap],
    }


def _summarize_mappings(data: dict[str, Any], pat: re.Pattern[str] | None, cap: int) -> dict[str, Any]:
    mappings = []
    for ctx_name, ctx in (data.get("contexts") or {}).items():
        raw_maps = (ctx or {}).get("mappings") or {}
        # WebMVC dispatcherServlets
        for servlet_name, entries in (raw_maps.get("dispatcherServlets") or {}).items():
            for e in entries or []:
                details = e.get("details") or {}
                cond = details.get("requestMappingConditions") or {}
                entry = {
                    "context": ctx_name,
                    "servlet": servlet_name,
                    "methods": cond.get("methods") or [],
                    "patterns": cond.get("patterns") or [],
                    "handler": e.get("handler"),
                    "predicate": e.get("predicate"),
                }
                if pat and not pat.search(json.dumps(entry, ensure_ascii=False)):
                    continue
                mappings.append(entry)
        # WebFlux dispatcherHandlers
        for handler_name, entries in (raw_maps.get("dispatcherHandlers") or {}).items():
            for e in entries or []:
                entry = {
                    "context": ctx_name,
                    "dispatcher_handler": handler_name,
                    "predicate": e.get("predicate"),
                    "handler": e.get("handler"),
                }
                if pat and not pat.search(json.dumps(entry, ensure_ascii=False)):
                    continue
                mappings.append(entry)
    return {
        "total": len(mappings),
        "returned": min(len(mappings), cap),
        "truncated": len(mappings) > cap,
        "mappings": mappings[:cap],
    }


def _summarize_conditions(data: dict[str, Any], pat: re.Pattern[str] | None, cap: int) -> dict[str, Any]:
    positive: list[dict[str, Any]] = []
    negative: list[dict[str, Any]] = []
    for ctx_name, ctx in (data.get("contexts") or {}).items():
        for name, matched in ((ctx or {}).get("positiveMatches") or {}).items():
            if pat and not pat.search(name):
                continue
            positive.append({"context": ctx_name, "class": name, "matched_count": len(matched or [])})
        for name, detail in ((ctx or {}).get("negativeMatches") or {}).items():
            if pat and not pat.search(name):
                continue
            not_matched = (detail or {}).get("notMatched") or []
            negative.append({
                "context": ctx_name,
                "class": name,
                "reasons": [m.get("message") for m in not_matched[:3] if isinstance(m, dict) and m.get("message")],
            })
    return {
        "positive_total": len(positive),
        "negative_total": len(negative),
        "positive_matches": positive[:cap],
        "negative_matches": negative[:cap],
        "truncated": len(positive) > cap or len(negative) > cap,
    }


def _summarize_jhi_metrics(data: dict[str, Any], pat: re.Pattern[str] | None, cap: int) -> dict[str, Any]:
    sections: dict[str, Any] = {}
    for section_name, section_val in data.items():
        if isinstance(section_val, dict):
            if pat:
                matched = {
                    k: v for k, v in section_val.items()
                    if pat.search(section_name) or pat.search(k)
                }
                if matched:
                    items = list(matched.items())
                    sections[section_name] = dict(items[:cap])
            else:
                items = list(section_val.items())
                sections[section_name] = {
                    "count": len(items),
                    "sample": dict(items[:min(15, cap)]),
                }
        elif not pat or pat.search(section_name):
            sections[section_name] = section_val
    return {"sections": sections}


def inspect_endpoint(
    service: str | None = None,
    endpoint: str = "",
    search: str | None = None,
    max_items: int = 100,
    instance_id: str | None = None,
    profile: str | None = None,
    config_dir: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Inspect read-only Spring Boot Actuator endpoints with filtering and caps."""
    ep = (endpoint or "").strip().lower()
    if ep not in INSPECT_ENDPOINTS:
        raise ValueError(
            f"Unsupported endpoint {endpoint!r}. Allowed: {', '.join(sorted(INSPECT_ENDPOINTS))}."
        )

    resolved, creds = resolve_actuator_profile(profile, config_dir)
    base_url = creds["url"].rstrip("/")
    auth_header = _get_auth(resolved, config_dir)
    target = _resolve_targets(
        base_url, auth_header, service=service, instance_id=instance_id, timeout=timeout
    )[0]

    _, data = _http_json(f"{target['actuator_base']}/{ep}", auth_header, timeout=timeout)
    if not isinstance(data, dict):
        raise ActuatorApiError(f"Unexpected /{ep} response.")

    pat = _compile_search(search)
    cap = max(1, min(int(max_items), 300))

    summarizers = {
        "caches": _summarize_caches,
        "scheduledtasks": _summarize_scheduledtasks,
        "mappings": _summarize_mappings,
        "conditions": _summarize_conditions,
        "jhi-metrics": _summarize_jhi_metrics,
    }
    summary = summarizers[ep](data, pat, cap)

    return {
        "profile": resolved,
        "server": base_url,
        "service": target["service"],
        "instance_id": target["instance_id"],
        "route": target["route"],
        "total_instances": target["total_instances"],
        "endpoint": ep,
        **summary,
    }
