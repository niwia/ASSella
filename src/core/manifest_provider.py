"""Provider facade.

The seam the rest of Assella talks to. It owns provider selection, credential
eligibility, health freshness, capability aggregation, canonical cache paths
and bundle provenance; the providers themselves only do their own acquisition
and health probes.

Selection is strict: an explicitly chosen provider serves every bundle and its
errors are reported to the user instead of being answered by a different
provider. The fallback chain in ``_ordered``/``_first`` is used for read-only
aggregations (contents, health, account stats, search, depot-key index) and for
the ``auto`` value, which no UI writes.

``core.morrenus_api`` is a compatibility shim over this module.
"""

from __future__ import annotations

import inspect
import logging
import os
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.providers import Capability, CapabilityNotSupported, ManifestProvider
from core.providers import registry
from core.omega_query import omega_workshop_info

logger = logging.getLogger(__name__)


def _redact_text(text, proxy_url=None) -> str:
    """Credential-safe rendering of transport errors for logs/returns."""
    try:
        from utils.kuroko.redact import redact_proxy_text

        return redact_proxy_text(text, proxy_url=proxy_url)
    except Exception:
        return str(text)


def _normalize_route(proxy_url=None, require_proxy: bool = False, what: str = "request"):
    """Normalize+validate an explicit proxy route (see utils.kuroko.redact).

    Raises RuntimeError/ValueError with credential-safe messages; facade
    functions convert to their own error shape. Runs first in every facade
    entry point — before cache reads, provider selection or any network
    access — so blank/whitespace/malformed routes refuse PRE-network.
    """
    from utils.kuroko.redact import normalize_proxy_route

    return normalize_proxy_route(proxy_url, require_proxy=require_proxy, what=what)


def _proxy_refusal(what: str) -> str:
    """Actionable fail-closed message for require_proxy without a proxy_url."""
    return (
        f"Refusing unproxied {what}: require_proxy is set but no explicit "
        "proxy_url was supplied. Supply the job's proxy_url or disable "
        "require_proxy; no direct network access was attempted."
    )


def _provider_proxy_support(provider, call_name: str) -> set:
    """Which of {proxy_url, require_proxy} ``provider.call_name`` accepts."""
    accepted = set()
    method = getattr(provider, call_name, None)
    if method is None:
        return accepted
    try:
        params = inspect.signature(method).parameters
    except (TypeError, ValueError):
        return accepted
    for name in ("proxy_url", "require_proxy"):
        if name in params:
            accepted.add(name)
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        accepted.update({"proxy_url", "require_proxy"})
    return accepted


def _call_provider(provider, call_name, args, kwargs, *, proxy_url=None, require_proxy=False):
    """Invoke one provider method, honoring a request-scoped proxy route.

    Routing rules (no global env/socket state is ever touched):

    * Neither ``proxy_url`` nor ``require_proxy``: legacy call, unchanged.
    * The Vapor adapter is proxy-capable through its engine (``core.at0m``
      owns every MRC/CDN request), so under a proxy route it is called
      directly there with ``allow_hubcap_fallback=False`` — the facade keeps
      owning any Hubcap fallback decision.
    * A provider method that accepts ``proxy_url``/``require_proxy`` kwargs
      receives exactly the ones it declares.
    * Any other provider under an explicit proxy route is refused *before*
      any network call with :class:`CapabilityNotSupported`: its transport
      (Hubcap ISP-bypass tiers, Ryuu/LuaTools warm-tunnel helper) would
      otherwise go direct or through a different tunnel than this job's.
    """
    wants_proxy = bool(proxy_url) or require_proxy
    if not wants_proxy:
        return getattr(provider, call_name)(*args, **kwargs)

    provider_id = str(getattr(getattr(provider, "meta", None), "id", "") or "")
    if provider_id == "vapor" and call_name == "generate_manifest":
        from core import at0m

        depot_key = kwargs.get("depot_key")
        if depot_key is None and len(args) >= 3:
            depot_key = args[2]
        return at0m.generate_single_manifest(
            args[0],
            args[1],
            depot_key=depot_key,
            force_fallback=False,
            allow_hubcap_fallback=False,
            proxy_url=proxy_url,
            require_proxy=require_proxy,
        )

    accepted = _provider_proxy_support(provider, call_name)
    if accepted:
        call_kwargs = dict(kwargs)
        if "proxy_url" in accepted:
            call_kwargs["proxy_url"] = proxy_url
        if "require_proxy" in accepted:
            call_kwargs["require_proxy"] = require_proxy
        return getattr(provider, call_name)(*args, **call_kwargs)

    raise CapabilityNotSupported(
        f"provider '{provider_id or '?'}' cannot honor an explicit per-request "
        f"proxy for {call_name}; refusing unproxied network access. Use a "
        "proxy-capable provider (Vapor/at0-m MRC+CDN) or disable require_proxy."
    )

_BUNDLE_ORDER = ("hubcap", "ryuu", "luatools")
_MANIFEST_ORDER = ("vapor", "hubcap", "ryuu", "luatools")
_DEFAULT_PROVIDER_ID = "hubcap"

# Optional UI seam for the Hubcap single-manifest fallback. Core never imports
# Qt; without a registered prompt the safe default is "no fallback".
_HUBCAP_FALLBACK_PROMPT: Optional[Callable[[str], bool]] = None
_HUBCAP_FALLBACK_DECISIONS: Dict[str, bool] = {}
_HUBCAP_FALLBACK_LOCK = threading.RLock()


def available_providers() -> List[ManifestProvider]:
    return registry.all_providers()


def get_provider(provider_id: str) -> Optional[ManifestProvider]:
    return registry.get(provider_id)


def providers_with(capability: Capability) -> List[ManifestProvider]:
    return registry.with_capability(capability)


def normalize_provider_id(provider_id: Any) -> str:
    """Canonical provider id: trimmed, lower-case, defaulting to Hubcap."""
    pid = str(provider_id or "").strip().lower()
    return pid or _DEFAULT_PROVIDER_ID


def _settings(settings=None):
    """Return the injected settings object, or the app-wide one lazily."""
    if settings is not None:
        return settings
    from utils.settings import get_settings

    return get_settings()


def active_provider_id(settings=None) -> str:
    """The stored provider id, with no eligibility fallback."""
    try:
        store = _settings(settings)
        value = store.value("manifest_bundle_provider", _DEFAULT_PROVIDER_ID, type=str) if store else None
        return normalize_provider_id(value)
    except Exception as e:
        logger.debug("[Providers] Could not read saved provider: %s", e)
        return _DEFAULT_PROVIDER_ID


@dataclass(frozen=True)
class ProviderSelection:
    """The saved choice plus whether it can currently be used."""

    provider_id: str
    eligible: bool
    reason: str = ""


def provider_credential_reason(provider_id: str, settings=None) -> str:
    """Why ``provider_id`` cannot be used yet, or an empty string when ready."""
    pid = normalize_provider_id(provider_id)
    if pid == "ryuu" and not _ryuu_configured(settings):
        return "Ryu auth key is not configured."
    if pid == "luatools" and not _luatools_authenticated():
        return "LuaTools is not logged in."
    return ""


def get_provider_selection(settings=None) -> ProviderSelection:
    """The saved provider and its current eligibility, without mutating it."""
    pid = active_provider_id(settings)
    if pid == "auto":
        return ProviderSelection(pid, True)

    provider = registry.get(pid)
    if provider is None:
        return ProviderSelection(pid, False, f"Manifest provider '{pid}' is not registered.")
    if not provider.supports(Capability.BUNDLE_DOWNLOAD):
        return ProviderSelection(pid, False, f"Manifest provider '{pid}' cannot download bundles.")
    reason = provider_credential_reason(pid, settings)
    return ProviderSelection(pid, not reason, reason)


def set_active_provider(provider_id: str, settings=None) -> str:
    """Persist an explicit provider choice and return its canonical id."""
    pid = normalize_provider_id(provider_id)
    if pid != "auto":
        provider = registry.get(pid)
        if provider is None:
            raise ValueError(f"Manifest provider '{pid}' is not registered.")
        if not provider.supports(Capability.BUNDLE_DOWNLOAD):
            raise ValueError(f"Manifest provider '{pid}' cannot download bundles.")
    store = _settings(settings)
    if store is None:
        raise RuntimeError("Settings are not available.")
    store.setValue("manifest_bundle_provider", pid)
    with _HUBCAP_FALLBACK_LOCK:
        _HUBCAP_FALLBACK_DECISIONS.clear()
    return pid


_PROVIDER_SHORT_LABELS = {
    "hubcap": "Hubcap",
    "ryuu": "Ryu",
    "vapor": "Vapor",
    "luatools": "LuaTools",
}

_PROVIDER_FULL_LABELS = {
    "hubcap": "Hubcap",
    "ryuu": "Ryu (beta)",
    "vapor": "Vapor",
    "luatools": "LuaTools (Luie)",
}


def get_provider_label(provider_id: str, full: bool = False) -> str:
    """Human-friendly label for ``provider_id`` (``auto`` resolves to its first pick)."""
    pid = (provider_id or "hubcap").strip().lower()
    if pid == "auto":
        order = _bundle_order()
        pid = order[0] if order else "hubcap"

    table = _PROVIDER_FULL_LABELS if full else _PROVIDER_SHORT_LABELS
    if pid in table:
        return table[pid]

    provider = get_provider(pid)
    if provider is not None and getattr(provider, "meta", None):
        return provider.meta.label
    return pid.title()


def get_active_provider_label(full: bool = False) -> str:
    """Returns the human-friendly display label of the active manifest provider."""
    return get_provider_label(active_provider_id(), full=full)


def active_provider_supports(capability: Capability, settings=None) -> bool:
    """Check if the currently active provider supports a given capability."""
    pid = active_provider_id(settings) if settings is not None else active_provider_id()
    if pid == "auto":
        order = _bundle_order()
        pid = order[0] if order else "hubcap"
    provider = get_provider(pid)
    if provider is not None:
        return provider.supports(capability)
    return False


def has_hubcap_api_key(settings=None) -> bool:
    """Whether a Hubcap API key is configured (the fallback consent gate)."""
    try:
        store = _settings(settings)
        value = store.value("morrenus_api_key", "", type=str) if store else ""
        return bool(str(value or "").strip())
    except Exception as e:
        logger.debug("[Providers] Could not read Hubcap API key: %s", e)
        return False


def external_provider_is_primary(settings=None) -> bool:
    """True when an explicit external provider is the primary selection.

    ``auto`` is deliberately not treated as external: choosing ``auto`` opts in
    to the documented fallback order. An explicit Ryu/LuaTools selection does
    not, and must never silently consume a Hubcap fallback.
    """
    return active_provider_id(settings) in ("ryuu", "luatools")


def set_hubcap_fallback_prompt(prompt: Optional[Callable[[str], bool]]) -> None:
    """Register the UI prompt used before a Hubcap fallback is attempted.

    The callback receives a human-readable reason and returns ``True`` only when
    the user approves Hubcap for this session/provider. Passing ``None`` removes
    the prompt; the default remains "do not fall back".
    """
    global _HUBCAP_FALLBACK_PROMPT
    with _HUBCAP_FALLBACK_LOCK:
        _HUBCAP_FALLBACK_PROMPT = prompt
        _HUBCAP_FALLBACK_DECISIONS.clear()


def request_hubcap_fallback(reason: str, *, key_present: bool = False) -> bool:
    """Ask whether Hubcap may be used, gated on a configured API key.

    One answer is remembered per active provider so a parallel depot fetch does
    not stack identical dialogs. There is no prompt in headless/test contexts,
    so the answer there is always ``False``.
    """
    if not (key_present or has_hubcap_api_key()):
        return False

    provider_id = active_provider_id()
    with _HUBCAP_FALLBACK_LOCK:
        if provider_id in _HUBCAP_FALLBACK_DECISIONS:
            return _HUBCAP_FALLBACK_DECISIONS[provider_id]

        prompt = _HUBCAP_FALLBACK_PROMPT
        if prompt is None:
            return False

        try:
            answer = bool(prompt(reason))
        except Exception:
            logger.exception("[Providers] Hubcap fallback prompt failed")
            answer = False
        _HUBCAP_FALLBACK_DECISIONS[provider_id] = answer
        return answer


def _ordered(capability: Capability, order: Tuple[str, ...]) -> List[ManifestProvider]:
    """Providers to try for ``capability``, explicit setting first."""
    if order is _BUNDLE_ORDER:
        order = _bundle_order()
    explicit = active_provider_id()
    ordered_ids: List[str] = []
    if explicit and explicit != "auto":
        ordered_ids.append(explicit)
    for pid in order:
        if pid not in ordered_ids:
            ordered_ids.append(pid)

    result: List[ManifestProvider] = []
    for pid in ordered_ids:
        provider = registry.get(pid)
        if provider is not None and provider.supports(capability):
            result.append(provider)
    return result


def _first(
    capability: Capability,
    order: Tuple[str, ...],
    call_name: str,
    *args,
    allow_provider: Optional[Callable[[ManifestProvider], bool]] = None,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
    **kwargs,
):
    """Call ``call_name`` on the first capable provider, falling back on error.

    Returns the provider result; raises :class:`CapabilityNotSupported` when no
    provider can do it, and re-raises the last provider error otherwise.
    ``proxy_url``/``require_proxy`` are request-scoped routing forwarded via
    :func:`_call_provider`; providers that cannot honor them are skipped
    before any network access under an explicit proxy route.
    """
    candidates = _ordered(capability, order)
    if not candidates:
        raise CapabilityNotSupported(f"no provider supports {capability.value}")

    last_error: Optional[Exception] = None
    for provider in candidates:
        if allow_provider is not None and not allow_provider(provider):
            logger.info(
                "[Providers] %s skipped by fallback policy", provider.meta.id
            )
            continue
        try:
            result = _call_provider(
                provider, call_name, args, kwargs,
                proxy_url=proxy_url, require_proxy=require_proxy,
            )
        except CapabilityNotSupported as e:
            last_error = e
            logger.debug("[Providers] %s cannot do %s", provider.meta.id, capability.value)
            continue
        except Exception as e:
            logger.warning(
                "[Providers] %s.%s failed: %s",
                provider.meta.id, call_name, _redact_text(e, proxy_url),
            )
            last_error = e
            continue

        if _is_failure(result):
            logger.info("[Providers] %s.%s returned no result; trying the next provider", provider.meta.id, call_name)
            continue
        return result

    if last_error is not None:
        raise last_error
    return None


def _is_failure(result: Any) -> bool:
    """True when a provider result means 'try the next provider'."""
    if result is None:
        return True
    if isinstance(result, tuple):
        return not result or not result[0]
    if isinstance(result, dict):
        return "error" in result and not result.get("results")
    return False


# -- facade API (mirrors core.morrenus_api) -------------------------------


def get_selected_branch(app_id) -> str:
    """The branch the user picked for this app, else its installed branch."""
    try:
        from utils.settings import get_settings

        settings = get_settings()
        if settings:
            selected = (settings.value(f"selected_branch/{app_id}", "", type=str) or "").strip()
            if selected:
                return selected
            installed = (settings.value(f"installed_branch/{app_id}", "", type=str) or "").strip()
            if installed:
                return installed
    except Exception as e:
        logger.debug("Could not read selected branch for %s: %s", app_id, e)
    return "public"


def get_manifest_zip_path(app_id, branch: str = "public") -> Path:
    """Canonical cache path for an app/branch bundle (provider-independent)."""
    from utils.helpers import get_base_path

    manifests_dir = Path(get_base_path()) / "hubcap_manifests"
    manifests_dir.mkdir(parents=True, exist_ok=True)
    if branch and branch != "public":
        return manifests_dir / f"accela_fetch_{app_id}_branch_{branch}.zip"
    return manifests_dir / f"accela_fetch_{app_id}.zip"


def _luatools_authenticated() -> bool:
    try:
        from core.lua_tools_api import LuaToolsAPI

        return bool(LuaToolsAPI.is_authenticated())
    except Exception as e:
        logger.debug("[Providers] Could not read LuaTools session: %s", e)
        return False


def _ryuu_configured(settings=None) -> bool:
    try:
        store = _settings(settings)
        value = store.value("ryuu_auth_key", "", type=str) if store else ""
        return bool(str(value or "").strip())
    except Exception:
        return False


def _bundle_order() -> Tuple[str, ...]:
    """Bundle provider order. Prefer Ryuu only when a key is configured."""
    if _ryuu_configured():
        return ("ryuu", "hubcap")
    return _BUNDLE_ORDER


def write_bundle_provenance(zip_path: Path | str, provider_id: str, branch: str = "public") -> None:
    """Stamp provenance metadata into the ZIP archive comment (no extra sidecar file)."""
    import json
    import time
    import zipfile

    p = Path(zip_path)
    if not p.is_file():
        return
    try:
        payload = json.dumps(
            {
                "provider": provider_id,
                "branch": branch or "public",
                "fetched_at": int(time.time()),
            },
            separators=(",", ":"),
        ).encode("utf-8")
        with zipfile.ZipFile(p, "a") as zf:
            zf.comment = payload
    except Exception as e:
        logger.debug(f"[Providers] Could not write ZIP provenance for {p.name}: {e}")


def read_bundle_provenance(zip_path: Path | str) -> Dict[str, Any]:
    """Read provenance metadata from a cached bundle's ZIP archive comment."""
    import json
    import zipfile

    p = Path(zip_path)
    if not p.is_file():
        return {}
    try:
        with zipfile.ZipFile(p, "r") as zf:
            if zf.comment:
                data = json.loads(zf.comment.decode("utf-8", errors="ignore"))
                if isinstance(data, dict):
                    return data
    except Exception as e:
        logger.debug(f"[Providers] Could not read ZIP provenance for {p.name}: {e}")
    return {}


def download_manifest(
    app_id,
    branch: str = "public",
    force_update: bool = True,
    provider_id: Optional[str] = None,
    *,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
) -> Tuple[Optional[str], Optional[str]]:
    """Download one bundle through the selected provider, or a forced adapter.

    ``provider_id`` is the consented-retry seam: it pins one provider for this
    call without consulting (or changing) the saved selection. The bundle and
    its provenance are always written here, so there is one acquisition path.

    ``proxy_url``/``require_proxy`` are request-scoped (see
    :func:`_call_provider`): providers that cannot honor the explicit route
    are refused before any network access. A usable cached bundle is served
    locally with no network when ``force_update`` is off, which is safe
    under ``require_proxy``; with ``force_update`` on and no proxy-capable
    bundle provider the call fails closed with an actionable error.
    Defaults preserve the legacy route exactly.
    """
    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "manifest bundle download")
    except Exception as e:
        return None, _redact_text(e)
    branch = branch or "public"
    explicit = normalize_provider_id(provider_id) if provider_id else active_provider_id()
    if explicit and explicit != "auto":
        provider = registry.get(explicit)
        if provider is None or not provider.supports(Capability.BUNDLE_DOWNLOAD):
            return None, f"Manifest provider '{explicit}' is not available."
        reason = provider_credential_reason(explicit)
        if reason:
            return None, reason
        candidates = [provider]
    else:
        candidates = _ordered(Capability.BUNDLE_DOWNLOAD, _BUNDLE_ORDER)

    if not candidates:
        return None, "No manifest provider is configured."

    target = get_manifest_zip_path(app_id, branch)

    if require_proxy and not force_update and target.is_file() and target.stat().st_size > 0:
        # Local cache only — no network needed, safe under a valid route.
        return str(target), None

    last_error: Optional[str] = None
    for provider in candidates:
        try:
            path, err = _call_provider(
                provider, "download_bundle",
                (app_id,), {"branch": branch, "dest_path": target, "force_update": force_update},
                proxy_url=proxy_url, require_proxy=require_proxy,
            )
        except CapabilityNotSupported as e:
            logger.debug("[Providers] %s cannot download bundles", provider.meta.id)
            last_error = _redact_text(e, proxy_url)
            continue
        except Exception as e:
            logger.warning(
                "[Providers] %s bundle download failed: %s",
                provider.meta.id, _redact_text(e, proxy_url),
            )
            last_error = _redact_text(e, proxy_url)
            continue

        if not path or err:
            last_error = _redact_text(err, proxy_url) if err else last_error
            continue

        if Path(path) != target:
            try:
                Path(target).parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(path), str(target))
            except OSError as e:
                return None, f"Could not store manifest bundle: {e}"
        write_bundle_provenance(target, provider.meta.id, branch)
        return str(target), None

    return None, last_error or "Manifest download failed."


def get_manifest_generator_label() -> str:
    """Human label for the active single-manifest generator(s)."""
    try:
        from core.at0m import get_manifest_generator_label as _at0m_label

        return _at0m_label()
    except Exception:
        return "the configured manifest provider"


def download_lua(
    app_id,
    branch: str = "public",
    provider_id: Optional[str] = None,
    use_cache: bool = True,
    *,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
) -> Tuple[Optional[str], Optional[str]]:
    """Fetch the raw .lua script for ``app_id`` through the selected provider.

    Reuses ``cached_luas/{app_id}.lua`` on public branch when ``use_cache=True``
    (a local read, safe under a *valid* ``require_proxy`` route), otherwise
    asks the selected provider supporting ``Capability.LUA_SCRIPT`` with the
    request-scoped ``proxy_url``/``require_proxy`` route (see
    :func:`_call_provider`). The route is normalized+validated first.
    """
    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "Lua script download")
    except Exception as e:
        return None, _redact_text(e)

    from utils.helpers import get_base_path

    app_id_str = str(app_id).strip()
    branch = branch or "public"
    cached_lua = Path(get_base_path()) / "cached_luas" / f"{app_id_str}.lua"
    if use_cache and branch == "public" and cached_lua.is_file():
        try:
            text = cached_lua.read_text(encoding="utf-8", errors="ignore")
            if text.strip():
                return text, None
        except OSError as e:
            logger.debug("[Providers] Could not read cached Lua %s: %s", cached_lua, e)

    explicit = normalize_provider_id(provider_id) if provider_id else active_provider_id()
    if explicit and explicit != "auto":
        provider = registry.get(explicit)
        if provider is None or not provider.supports(Capability.LUA_SCRIPT):
            return None, f"Manifest provider '{explicit}' does not support Lua script downloads."
        reason = provider_credential_reason(explicit)
        if reason:
            return None, reason
        candidates = [provider]
    else:
        candidates = _ordered(Capability.LUA_SCRIPT, _BUNDLE_ORDER)

    if not candidates:
        return None, "No provider supports Lua script downloads."

    last_error: Optional[str] = None
    for provider in candidates:
        try:
            lua_text, err = _call_provider(
                provider, "download_lua", (app_id_str,), {"branch": branch},
                proxy_url=proxy_url, require_proxy=require_proxy,
            )
        except CapabilityNotSupported as e:
            logger.debug("[Providers] %s cannot download Lua: %s", provider.meta.id, _redact_text(e, proxy_url))
            last_error = _redact_text(e, proxy_url)
            continue
        except Exception as e:
            logger.warning("[Providers] %s.download_lua failed: %s", provider.meta.id, _redact_text(e, proxy_url))
            last_error = _redact_text(e, proxy_url)
            continue

        if lua_text and not err:
            if branch == "public":
                try:
                    cached_lua.parent.mkdir(parents=True, exist_ok=True)
                    cached_lua.write_text(lua_text, encoding="utf-8")
                except OSError as e:
                    logger.debug("[Providers] Could not cache Lua for %s: %s", app_id_str, e)
            return lua_text, None
        last_error = _redact_text(err, proxy_url) if err else last_error

    return None, last_error or "Lua download failed."


def generate_single_manifest(
    depot_id,
    manifest_id,
    depot_key: Optional[Any] = None,
    force_hubcap: bool = False,
    *,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
) -> Tuple[Optional[bytes], Optional[str]]:
    """Generate one depot manifest through the provider order.

    ``proxy_url``/``require_proxy`` are request-scoped: Vapor/at0-m (the
    primary path) honors them for every MRC/CDN request; a Hubcap fallback
    that cannot honor the explicit route is refused before any network
    access (and before any consent prompt) with an actionable error.
    Defaults preserve the legacy route exactly.
    """
    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "single-manifest generation")
    except Exception as e:
        return None, _redact_text(e)

    if not force_hubcap:
        try:
            from core.at0m import get_manifest_provider

            if get_manifest_provider() == "hubcap":
                force_hubcap = True
        except Exception as e:
            logger.debug("[Providers] Could not read MRC provider setting: %s", e)

    order = _MANIFEST_ORDER[1:] if force_hubcap else _MANIFEST_ORDER
    denied_reason: List[str] = []
    fallback_reason = (
        f"Depot {depot_id} (manifest {manifest_id}) could not be generated by "
        f"{get_manifest_generator_label()}."
    )

    def _allow(provider: ManifestProvider) -> bool:
        # Under an explicit proxy route, never even offer a Hubcap fallback
        # whose transport cannot honor it — refuse before prompting/network.
        if (
            (proxy_url or require_proxy)
            and provider.meta.id == "hubcap"
            and "proxy_url" not in _provider_proxy_support(provider, "generate_manifest")
        ):
            denied_reason.append(
                "Hubcap cannot honor the explicit per-request proxy; refusing "
                "unproxied network access. Use the Vapor/at0-m MRC+CDN path "
                "with proxy_url, or disable require_proxy."
            )
            return False
        # Explicit Hubcap calls (force_hubcap / provider_id="hubcap") are a
        # direct user choice and must not prompt again.
        if force_hubcap or provider.meta.id != "hubcap":
            return True
        if not external_provider_is_primary():
            return True
        if not has_hubcap_api_key():
            denied_reason.append(
                "Hubcap fallback is unavailable because no Hubcap API key is configured."
            )
            return False
        if not request_hubcap_fallback(fallback_reason):
            denied_reason.append("Hubcap fallback was declined.")
            return False
        return True

    try:
        result = _first(
            Capability.SINGLE_MANIFEST,
            order,
            "generate_manifest",
            depot_id,
            manifest_id,
            depot_key=depot_key,
            allow_provider=_allow,
            proxy_url=proxy_url,
            require_proxy=require_proxy,
        )
    except CapabilityNotSupported as e:
        # Under an explicit proxy route the actionable refusal is the useful
        # error; otherwise keep the legacy summary.
        if proxy_url or require_proxy:
            return None, _redact_text(e, proxy_url)
        return None, "No provider can generate a single manifest."
    except Exception as e:
        return None, _redact_text(e, proxy_url)
    if result is None and denied_reason:
        return None, denied_reason[0]
    return result if result is not None else (None, "Manifest generation failed.")


def generate_manifests_batch(
    items: List[Tuple[Any, Any, Optional[Any]]],
    max_workers: int = 4,
    force_hubcap: bool = False,
    *,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
) -> Tuple[Dict[str, bytes], List[Tuple[str, str]]]:
    """Generate multiple single depot manifests concurrently via the controller.

    ``items`` is a list of ``(depot_id, manifest_id, depot_key)`` tuples.
    Returns ``(manifest_bytes_by_depot_id, failed[(depot_id, error)])``.
    ``proxy_url``/``require_proxy`` are forwarded request-scoped to every
    per-depot generation (the same explicit route for the whole batch).
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    normalized = [(str(did), str(mid), key) for did, mid, key in (items or [])]
    if not normalized:
        return {}, []

    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "single-manifest generation")
    except Exception as e:
        msg = _redact_text(e)
        return {}, [(did, msg) for did, _mid, _key in normalized]

    # Only hand proxy kwargs down when a route was requested, keeping the
    # default-path call shape identical for internal collaborators/doubles.
    _proxy_kw = (
        {"proxy_url": proxy_url, "require_proxy": require_proxy}
        if (proxy_url or require_proxy)
        else {}
    )

    succeeded: Dict[str, bytes] = {}
    failed: List[Tuple[str, str]] = []

    if len(normalized) == 1 or max_workers <= 1:
        for did, mid, key in normalized:
            raw_bytes, err = generate_single_manifest(
                did, mid, depot_key=key, force_hubcap=force_hubcap, **_proxy_kw
            )
            if raw_bytes:
                succeeded[did] = raw_bytes
            else:
                failed.append((did, _redact_text(err, proxy_url) if err else "unknown error"))
        return succeeded, failed

    workers = max(1, min(max_workers, len(normalized)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {
            pool.submit(
                generate_single_manifest,
                did,
                mid,
                depot_key=key,
                force_hubcap=force_hubcap,
                **_proxy_kw,
            ): did
            for did, mid, key in normalized
        }
        for fut in as_completed(future_map):
            did = future_map[fut]
            try:
                raw_bytes, err = fut.result()
            except Exception as e:
                raw_bytes, err = None, _redact_text(e, proxy_url)
            if raw_bytes:
                succeeded[did] = raw_bytes
            else:
                failed.append((did, err or "unknown error"))

    return succeeded, failed


def fetch_workshop_manifest(
    published_file_id: Any,
    api_key: Optional[str] = None,
    dest_dir: Optional[Any] = None,
    force_hubcap: bool = False,
    *,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Resolve and fetch a Steam Workshop item manifest through the controller.

    1. Resolves ``consumer_app_id`` + ``hcontent_file`` via Steam WebAPI and checks
       local ``workshop_keys.txt`` / ``depot_keys.db`` for a cached root AppKey.
    2. When key + hcontent exist, generates via ``generate_single_manifest`` (Vapor
       Wudrm/ManifestDeX race -> Steam CDN).
    3. Otherwise delegates to the first provider supporting ``Capability.WORKSHOP``
       (e.g. Hubcap ``/generate/workshopmanifest/{wid}``).

    ``proxy_url``/``require_proxy`` route *every* step request-scoped: the
    WebAPI resolution POST, the single-manifest generation, and any provider
    fallback. Under ``require_proxy`` without a ``proxy_url`` this returns
    before any network access; providers that cannot honor the explicit
    route are refused rather than attempted unproxied. Defaults preserve
    the legacy direct WebAPI POST exactly.
    """
    import requests
    from utils.helpers import get_base_path
    from utils.network_status import is_hard_offline
    from utils.paths import Paths

    if is_hard_offline():
        return None, "Offline (no internet connectivity)."

    wid_str = str(published_file_id).strip()
    logger.info("[Workshop] Requesting manifest for Workshop Item %s...", wid_str)

    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "Workshop manifest lookup")
    except Exception as e:
        return None, _redact_text(e)

    workshop_keys_file = Paths.workshop_keys()
    known_keys: Dict[str, str] = {}
    if workshop_keys_file.exists():
        try:
            for line in workshop_keys_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = line.strip().split(";")
                if len(parts) >= 2:
                    known_keys[parts[0].strip()] = parts[1].strip()
        except Exception as e:
            logger.debug("[Workshop] Could not load %s: %s", workshop_keys_file, e)

    details_title = ""

    def _try_generate(consumer_app: str, hcontent: str, title: str) -> Optional[Dict[str, Any]]:
        depot_key = known_keys.get(consumer_app)
        if not depot_key and consumer_app:
            try:
                from managers.depot_key_manager import DepotKeyManager

                dkm = DepotKeyManager.get_instance()
                depot_key = dkm.get_depot_key(consumer_app) or dkm.get_depot_keys(consumer_app).get(consumer_app)
            except Exception as e:
                logger.debug("[Workshop] DepotKeyManager lookup failed: %s", e)
            if depot_key:
                try:
                    workshop_keys_file.parent.mkdir(parents=True, exist_ok=True)
                    with open(workshop_keys_file, "a", encoding="utf-8") as f:
                        f.write(f"{consumer_app};{depot_key}\n")
                    logger.info("[Workshop] Auto-resolved and cached depot key for App %s", consumer_app)
                except OSError as e:
                    logger.debug("[Workshop] Could not append key to %s: %s", workshop_keys_file, e)

        if consumer_app and hcontent and hcontent != "0" and depot_key:
            raw_bytes, err = generate_single_manifest(
                consumer_app,
                hcontent,
                depot_key=depot_key,
                force_hubcap=force_hubcap,
                **(
                    {"proxy_url": proxy_url, "require_proxy": require_proxy}
                    if (proxy_url or require_proxy)
                    else {}
                ),
            )
            if raw_bytes and not err:
                from utils.steam_manifest import save_manifest_with_sidecar

                target_dir = Path(dest_dir or (get_base_path() / "manifests"))
                mf, _ = save_manifest_with_sidecar(
                    consumer_app, hcontent, raw_bytes, target_dir
                )
                logger.info("[Workshop] Fetched workshop manifest %s via single-manifest pipeline.", mf.name)
                return {
                    "appid": consumer_app,
                    "manifest_id": hcontent,
                    "depot_key": depot_key,
                    "manifest_path": str(mf),
                    "title": title,
                }
        return None

    # Rust-first: the omega_factor `workshop-info` subcommand resolves
    # consumer/hcontent without the WebAPI hop and honors proxy routes.
    # Any miss (or non-modern kind) falls through to the WebAPI path below.
    try:
        wid_int = int(wid_str)
    except (TypeError, ValueError):
        wid_int = None
    if wid_int is not None:
        try:
            res = omega_workshop_info(
                [wid_int], proxy=proxy_url, require_proxy=require_proxy, timeout=45
            )
        except Exception as e:
            logger.debug(
                "[Workshop] omega workshop-info helper failed (%s); falling back to WebAPI.",
                _redact_text(e, proxy_url),
            )
            res = None
        if res is not None:
            if res.ok and isinstance(res.data, dict):
                items = res.data.get("items") or []
                item = items[0] if items else None
                if isinstance(item, dict):
                    details_title = str(item.get("title") or "")
                    if item.get("kind") == "modern_manifest":
                        generated = _try_generate(
                            str(item.get("consumer_appid") or ""),
                            str(item.get("hcontent_file") or ""),
                            details_title,
                        )
                        if generated is not None:
                            return generated, None
                    else:
                        logger.debug(
                            "[Workshop] omega workshop-info kind=%s for item %s; falling back to WebAPI.",
                            item.get("kind"),
                            wid_str,
                        )
                else:
                    logger.debug(
                        "[Workshop] omega workshop-info returned no items for %s; falling back to WebAPI.",
                        wid_str,
                    )
            else:
                logger.debug(
                    "[Workshop] omega workshop-info miss kind=%s detail=%s; falling back to WebAPI.",
                    res.error_kind,
                    res.detail,
                )

    try:
        details_url = "https://api.steampowered.com/ISteamRemoteStorage/GetPublishedFileDetails/v1/"
        if proxy_url:
            # Request-scoped hard route: explicit proxy or sanitized raise,
            # never a direct retry (see utils.kuroko.pool.stealth_http_request).
            from utils.kuroko import stealth_http_request

            r_details = stealth_http_request(
                "POST",
                details_url,
                data={"itemcount": 1, "publishedfileids[0]": wid_str},
                timeout=8,
                proxy_url=proxy_url,
                require_proxy=require_proxy,
            )
        elif require_proxy:
            raise RuntimeError(_proxy_refusal("Workshop manifest lookup"))
        else:
            r_details = requests.post(
                details_url,
                data={"itemcount": 1, "publishedfileids[0]": wid_str},
                timeout=8,
            )
        if r_details.status_code == 200:
            details_list = r_details.json().get("response", {}).get("publishedfiledetails", [])
            if details_list:
                details = details_list[0]
                details_title = str(details.get("title") or "")
                consumer_app = str(
                    details.get("consumer_app_id") or details.get("creator_app_id") or ""
                ).strip()
                hcontent = str(details.get("hcontent_file") or "").strip()
                generated = _try_generate(consumer_app, hcontent, details_title)
                if generated is not None:
                    return generated, None
    except Exception as e:
        logger.warning("[Workshop] Primary Steam WebAPI/CDN resolution failed (%s); checking Workshop providers.", _redact_text(e, proxy_url))

    ws_providers = providers_with(Capability.WORKSHOP)
    if not ws_providers:
        return None, "No configured provider supports Workshop manifest downloads."

    last_error: Optional[str] = None
    for provider in ws_providers:
        if (
            (proxy_url or require_proxy)
            and provider.meta.id == "hubcap"
            and "proxy_url" not in _provider_proxy_support(provider, "fetch_workshop_manifest")
        ):
            last_error = (
                "Hubcap cannot honor the explicit per-request proxy for Workshop "
                "manifests; refusing unproxied network access. Use the "
                "Vapor/at0-m path with proxy_url, or disable require_proxy."
            )
            continue
        if provider.meta.id == "hubcap" and not force_hubcap and external_provider_is_primary():
            if not api_key and not has_hubcap_api_key():
                last_error = "Hubcap workshop fallback is unavailable because no Hubcap API key is configured."
                continue
            if not request_hubcap_fallback(
                f"Workshop item {wid_str} needs a root AppKey or manifest from Hubcap.",
                key_present=bool(api_key),
            ):
                last_error = "Hubcap fallback was declined."
                continue

        try:
            res, err = _call_provider(
                provider, "fetch_workshop_manifest", (wid_str,),
                {"api_key": api_key, "dest_dir": dest_dir},
                proxy_url=proxy_url, require_proxy=require_proxy,
            )
            if res and not err:
                if details_title and not res.get("title"):
                    res["title"] = details_title
                return res, None
            last_error = _redact_text(err, proxy_url) if err else last_error
        except CapabilityNotSupported as e:
            logger.debug("[Workshop] %s cannot fetch workshop manifests: %s", provider.meta.id, _redact_text(e, proxy_url))
            last_error = _redact_text(e, proxy_url)
            continue
        except Exception as e:
            last_error = _redact_text(e, proxy_url)

    return None, last_error or "Workshop manifest download failed."


def _contents_from_cache(app_id, branch: str = "public") -> Dict[str, Any]:
    """Derive bundle contents from the cached ZIP (for providers without /contents)."""
    import zipfile

    path = get_manifest_zip_path(app_id, branch)
    if not path.is_file():
        return {}
    try:
        with zipfile.ZipFile(path) as zf:
            names = [os.path.basename(n) for n in zf.namelist() if n.endswith(".manifest")]
    except (OSError, zipfile.BadZipFile):
        return {}

    manifests = []
    for name in names:
        parts = name[: -len(".manifest")].split("_")
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            manifests.append({"depot_id": parts[0], "manifest_id": parts[1]})
    return {
        "zip_exists": True,
        "manifest_count": len(manifests),
        "manifests": manifests,
        "depot_ids": {m["depot_id"] for m in manifests},
        "manifest_map": {m["depot_id"]: m["manifest_id"] for m in manifests},
    }


def get_manifest_contents(
    app_id, branch: str = "public", *, proxy_url: Optional[str] = None, require_proxy: bool = False
) -> Dict[str, Any]:
    """Bundle contents, optionally over a request-scoped proxy route.

    Under ``require_proxy`` a provider that cannot honor the route is
    skipped before any network access and the local cached-ZIP derivation
    (:func:`_contents_from_cache`, no network) answers instead. An invalid
    route itself refuses before any branch/cache use.
    """
    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "manifest contents lookup")
    except Exception as e:
        return {"error": _redact_text(e)}
    try:
        result = _first(
            Capability.CONTENTS, _BUNDLE_ORDER, "get_contents", app_id, branch=branch,
            proxy_url=proxy_url, require_proxy=require_proxy,
        ) or {}
    except CapabilityNotSupported:
        result = {}
    except Exception as e:
        result = {"error": _redact_text(e, proxy_url)}

    if not result or "error" in result:
        derived = _contents_from_cache(app_id, branch)
        if derived:
            return derived
    return result


def fetch_depot_keys_index(
    etag: Optional[str] = None, *, proxy_url: Optional[str] = None, require_proxy: bool = False
) -> Dict[str, Any]:
    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "depot-key index fetch")
    except Exception as e:
        return {"ok": False, "error": _redact_text(e)}
    try:
        return _first(
            Capability.DEPOT_KEY_INDEX, _BUNDLE_ORDER, "get_depot_key_index", etag=etag,
            proxy_url=proxy_url, require_proxy=require_proxy,
        ) or {}
    except CapabilityNotSupported as e:
        if proxy_url or require_proxy:
            return {"ok": False, "error": _redact_text(e, proxy_url)}
        return {"ok": False, "error": "No provider exposes a depot-key index."}
    except Exception as e:
        return {"ok": False, "error": _redact_text(e, proxy_url)}


def get_hubcap_depot_keys(
    force: bool = False,
    allow_network: bool = False,
    *,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
) -> Dict[str, Any]:
    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "depot-key index fetch")
    except Exception as e:
        return {"error": _redact_text(e)}
    try:
        return _first(
            Capability.DEPOT_KEY_INDEX,
            _BUNDLE_ORDER,
            "get_hubcap_depot_keys",
            force=force,
            allow_network=allow_network,
            proxy_url=proxy_url,
            require_proxy=require_proxy,
        ) or {}
    except CapabilityNotSupported as e:
        if proxy_url or require_proxy:
            return {"error": _redact_text(e, proxy_url)}
        return {"error": "No provider exposes a depot-key index."}
    except Exception as e:
        return {"error": _redact_text(e, proxy_url)}


def get_manifest_status(
    app_id, *, proxy_url: Optional[str] = None, require_proxy: bool = False
) -> Dict[str, Any]:
    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "manifest status lookup")
    except Exception as e:
        return {"status": "unknown", "error": _redact_text(e)}
    try:
        return _first(
            Capability.CONTENTS, _BUNDLE_ORDER, "get_manifest_status", app_id,
            proxy_url=proxy_url, require_proxy=require_proxy,
        ) or {}
    except CapabilityNotSupported as e:
        if proxy_url or require_proxy:
            return {"status": "unknown", "error": _redact_text(e, proxy_url)}
        return {"status": "unknown"}
    except Exception:
        return {"status": "unknown"}


def _normalize_store_search_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize one storesearch item, preserving badge metadata when present."""
    result: Dict[str, Any] = {
        "game_id": str(item.get("id")),
        "game_name": item.get("name") or "Unknown",
        "manifest_available": True,
    }
    type_value = item.get("type") or item.get("app_type")
    if type_value:
        result["type"] = item.get("type") or type_value
        result["app_type"] = item.get("app_type") or type_value
    if item.get("platforms"):
        result["platforms"] = item.get("platforms")
    if item.get("tiny_image"):
        result["tiny_image"] = item.get("tiny_image")
    if item.get("header_image"):
        result["header_image"] = item.get("header_image")
    capsule = item.get("capsule") or item.get("capsule_image") or item.get("small_capsule")
    if capsule:
        result["capsule"] = capsule
    return result


def _search_steam_store(query: str, limit: int = 100) -> Dict[str, Any]:
    """Search fallback when no provider exposes a search endpoint (e.g. Hubcap off)."""
    try:
        import requests

        resp = requests.get(
            "https://store.steampowered.com/api/storesearch/",
            params={"term": query, "l": "en", "cc": "us"},
            timeout=8,
        )
        items = (resp.json() or {}).get("items") or []
    except Exception as e:
        return {"error": f"Search failed: {e}"}

    results = [
        _normalize_store_search_item(item)
        for item in items
        if isinstance(item, dict) and item.get("id")
    ]
    return {"results": results[:limit], "total_count": len(results)}


# Community SearchApps is a best-effort fallback behind the Store search.
# When the host stops answering, a failure pauses the community endpoint
# briefly so searches stay on the Store-only path (same breaker pattern
# as SteamCMD).
_COMMUNITY_SEARCH_LOCK = threading.Lock()
_COMMUNITY_DOWN_UNTIL = 0.0
COMMUNITY_SEARCH_PAUSE_SECONDS = 120


def _community_search_paused() -> bool:
    with _COMMUNITY_SEARCH_LOCK:
        return time.time() < _COMMUNITY_DOWN_UNTIL


def _community_note_failure(err: object) -> None:
    global _COMMUNITY_DOWN_UNTIL
    with _COMMUNITY_SEARCH_LOCK:
        if time.time() < _COMMUNITY_DOWN_UNTIL:
            return
        _COMMUNITY_DOWN_UNTIL = time.time() + COMMUNITY_SEARCH_PAUSE_SECONDS
    logger.warning(
        f"[SteamSearch] Community search unreachable ({err}); "
        f"using Store search directly for {COMMUNITY_SEARCH_PAUSE_SECONDS // 60} min."
    )


def _community_note_success() -> None:
    global _COMMUNITY_DOWN_UNTIL
    with _COMMUNITY_SEARCH_LOCK:
        _COMMUNITY_DOWN_UNTIL = 0.0


def _search_steam_community(query: str, limit: int = 100) -> Dict[str, Any]:
    """Search Steam Store first, then the Community SearchApps endpoint.

    The Store search is queried first (it carries type/platform/image
    metadata); Community SearchApps is only a fallback when the Store
    returns no matches or fails. When the community endpoint is paused
    by the breaker above, searches stay Store-only; a community failure
    still pauses it briefly, and a list answer still notes success.
    """
    import urllib.parse
    import requests

    if _community_search_paused():
        return _search_steam_store(query, limit)

    store_out = _search_steam_store(query, limit)
    if isinstance(store_out, dict) and store_out.get("results"):
        return store_out

    try:
        encoded = urllib.parse.quote(query.strip())
        url = f"https://steamcommunity.com/actions/SearchApps/{encoded}"
        resp = requests.get(
            url, timeout=(3, 5), headers={"User-Agent": "ASSella/3.0"}
        )
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, list):
                _community_note_success()
                results = [
                    {
                        "game_id": str(item.get("appid")),
                        "game_name": item.get("name") or "Unknown",
                        "header_image": item.get("logo") or item.get("icon") or "",
                        "manifest_available": True,
                    }
                    for item in data
                    if isinstance(item, dict) and item.get("appid")
                ]
                if results:
                    return {"results": results[:limit], "total_count": len(results)}
    except Exception as e:
        logger.debug(f"[SteamSearch] Community search failed: {e}")
        _community_note_failure(e)
    return store_out


_ryuu_catalog_cache: Dict[str, Any] = {"mtime": 0.0, "entries": None}


def _search_ryuu_local_catalog(query: str, limit: int = 100) -> Optional[Dict[str, Any]]:
    """Search the optional user-downloaded ryuu_games.json if present on disk."""
    try:
        from utils.helpers import get_base_path
        import json

        db_path = Path(get_base_path()) / "ryuu_games.json"
        if not db_path.is_file():
            return None

        mtime = db_path.stat().st_mtime
        if _ryuu_catalog_cache["entries"] is None or _ryuu_catalog_cache["mtime"] != mtime:
            raw = json.loads(db_path.read_text(encoding="utf-8", errors="ignore"))
            entries = []
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, dict):
                        aid = str(item.get("appid") or item.get("id") or "").strip()
                        name = str(item.get("name") or item.get("title") or "").strip()
                        if aid and name:
                            entries.append((aid, name, name.lower()))
            elif isinstance(raw, dict):
                for aid, val in raw.items():
                    if isinstance(val, dict):
                        name = str(val.get("name") or val.get("title") or "").strip()
                    else:
                        name = str(val or "").strip()
                    if aid and name:
                        entries.append((str(aid), name, name.lower()))
            _ryuu_catalog_cache["entries"] = entries
            _ryuu_catalog_cache["mtime"] = mtime

        q_lower = query.strip().lower()
        if not q_lower:
            return None

        matches = []
        for aid, name, name_lower in _ryuu_catalog_cache["entries"]:
            if q_lower in name_lower or q_lower == aid:
                matches.append({
                    "game_id": aid,
                    "game_name": name,
                    "header_image": f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{aid}/header.jpg",
                    "manifest_available": True,
                })
                if len(matches) >= limit:
                    break
        return {"results": matches, "total_count": len(matches)}
    except Exception as e:
        logger.debug(f"[RyuuCatalog] Offline catalog search error: {e}")
        return None


def search_games(query: str, limit: int = 100) -> Dict[str, Any]:
    active = active_provider_id()
    if active == "hubcap":
        try:
            result = _first(Capability.SEARCH, _BUNDLE_ORDER, "search", query, limit=limit)
            if result and "error" not in result:
                return result
        except Exception as e:
            logger.debug("[Providers] Hubcap search failed: %s", e)
    elif active == "ryuu":
        local_res = _search_ryuu_local_catalog(query, limit=limit)
        if local_res is not None and local_res.get("results"):
            return local_res
    return _search_steam_community(query, limit)


def get_user_stats(force: bool = False) -> Dict[str, Any]:
    try:
        return _first(Capability.ACCOUNT_STATS, _BUNDLE_ORDER, "get_user_stats", force=force) or {}
    except CapabilityNotSupported:
        return {}
    except Exception as e:
        return {"error": str(e)}


def get_generate_usage(force: bool = False) -> Dict[str, Any]:
    try:
        return _first(Capability.ACCOUNT_STATS, _BUNDLE_ORDER, "get_generate_usage", force=force) or {}
    except CapabilityNotSupported:
        return {}
    except Exception as e:
        return {"error": str(e)}


def get_all_hubcap_stats(force: bool = False) -> Dict[str, Any]:
    try:
        return _first(Capability.ACCOUNT_STATS, _BUNDLE_ORDER, "get_account_stats", force=force) or {}
    except CapabilityNotSupported:
        return {}
    except Exception as e:
        return {"error": str(e)}


HEALTH_OK_TTL = 300.0
HEALTH_ERR_TTL = 60.0
_HEALTH_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def _now() -> float:
    """Indirection so tests can drive the health TTL with a fake clock."""
    return time.time()


def get_cached_health(provider_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Return cached health dict for provider_id if still within TTL, else None."""
    pid = normalize_provider_id(provider_id or active_provider_id())
    entry = _HEALTH_CACHE.get(pid)
    if not entry:
        return None
    ts, payload = entry
    ttl = HEALTH_OK_TTL if payload.get("status") == "healthy" else HEALTH_ERR_TTL
    if (_now() - ts) < ttl:
        return dict(payload)
    return None


def check_health(force: bool = False, provider_id: Optional[str] = None) -> Dict[str, Any]:
    """Health of the selected provider, cached here and nowhere else.

    Deliberately not routed through ``_first``: caching a fallback provider's
    answer under the active id would tell the UI that e.g. LuaTools is online
    when Hubcap is the one that responded. Provider probes are pure; this
    facade owns the one healthy/unhealthy TTL.
    """
    pid = normalize_provider_id(provider_id or active_provider_id())
    if not force:
        cached = get_cached_health(pid)
        if cached is not None:
            return cached

    res: Dict[str, Any]
    try:
        provider = registry.get(pid)
        if provider is None or not provider.supports(Capability.HEALTH):
            res = {"status": "unknown"}
        else:
            res = provider.check_health(force=force) or {"status": "unknown"}
    except CapabilityNotSupported:
        res = {"status": "unknown"}
    except Exception as e:
        res = {"status": "unhealthy", "error": str(e)}
    _HEALTH_CACHE[pid] = (_now(), dict(res))
    return res


def mark_hubcap_manifest_used() -> None:
    """Compatibility passthrough (the flag is Hubcap-specific)."""
    from core.providers import hubcap_impl

    hubcap_impl.mark_hubcap_manifest_used()


def pop_hubcap_manifest_used() -> bool:
    """Compatibility passthrough (the flag is Hubcap-specific)."""
    from core.providers import hubcap_impl

    return hubcap_impl.pop_hubcap_manifest_used()


__all__ = [
    "available_providers",
    "get_provider",
    "providers_with",
    "normalize_provider_id",
    "active_provider_id",
    "ProviderSelection",
    "provider_credential_reason",
    "get_provider_selection",
    "set_active_provider",
    "get_provider_label",
    "get_active_provider_label",
    "active_provider_supports",
    "get_selected_branch",
    "get_manifest_zip_path",
    "write_bundle_provenance",
    "read_bundle_provenance",
    "get_manifest_generator_label",
    "download_lua",
    "download_manifest",
    "generate_single_manifest",
    "generate_manifests_batch",
    "fetch_workshop_manifest",
    "get_manifest_contents",
    "fetch_depot_keys_index",
    "get_hubcap_depot_keys",
    "get_manifest_status",
    "search_games",
    "get_user_stats",
    "get_generate_usage",
    "get_all_hubcap_stats",
    "check_health",
    "get_cached_health",
    "mark_hubcap_manifest_used",
    "pop_hubcap_manifest_used",
]
