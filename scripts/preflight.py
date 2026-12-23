"""Check the configuration before the connector starts.

Run after filling in ``.env``:

    docker compose run --rm connector python scripts/preflight.py
    python scripts/preflight.py            # without Docker

Each check answers a question that would otherwise come back later as a
confusing failure: a missing key pair is a launch that dies halfway, a
trailing slash on the public URL is Canvas calling the redirect URI
unregistered, a wrong Iris token is documents that never convert.

It also asks Iris whether it is reachable, open, and taking the token.
``--offline`` skips that, for when Iris is not up yet.

Exits 0 when the connector should start, 1 otherwise. Warnings never fail
the run; they mark settings that are allowed but rarely what was meant.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Run by path, sys.path[0] is scripts/; the connector package is one up.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

errors: list[str] = []
warnings: list[str] = []


def _secret(value: object) -> str:
    if value is None:
        return ""
    get = getattr(value, "get_secret_value", None)
    return (get() if callable(get) else str(value)).strip()


def _text(settings: object, name: str) -> str:
    return str(getattr(settings, name, "") or "").strip()


def main() -> int:
    try:
        from connector.config import settings
    except Exception as exc:  # any failure to load is fatal here
        print(f"FAIL: the configuration could not be loaded: {exc}", file=sys.stderr)
        print("      Compare .env with .env.example.", file=sys.stderr)
        return 1

    production = _text(settings, "environment").lower() != "dev"

    from connector.config import PUBLIC_IRIS_URL
    from connector.conversion.iris.client import uses_public_iris

    if uses_public_iris():
        print(
            f"INFO: converting with the public Iris at {PUBLIC_IRIS_URL}, the default. "
            "Anyone who can reach it can read what it converted, so keep the privacy "
            "check on. For an Iris of your own, set IRIS_API_BASE_URL and IRIS_API_TOKEN."
        )
    elif not _secret(settings.iris_api_token):
        warnings.append(
            "IRIS_API_TOKEN is not set. That works only with an open Iris, and an open "
            "Iris lets anyone who can reach it read every converted document. Set "
            "server.api_token in Iris and the same value here."
        )
    if "--offline" not in sys.argv:
        _check_conversion_service()

    for name in ("token_encryption_key", "csrf_secret_key"):
        if not _secret(getattr(settings, name, None)):
            message = (
                f"{name.upper()} is not set. Generate both keys with "
                "`python -m connector.tools.generate_keys` and add them to .env."
            )
            (errors if production else warnings).append(message)

    if not settings.lti_enabled:
        warnings.append(
            "LTI_ENABLED is false: the connector starts, but Canvas launches and the "
            "background workers stay off."
        )
        _report()
        return 1 if errors else 0

    public_url = _text(settings, "lti_public_url")
    if not public_url:
        errors.append("LTI_PUBLIC_URL is not set. Canvas needs the connector's public https address.")
    else:
        if not public_url.startswith("https://"):
            warnings.append(f"LTI_PUBLIC_URL is {public_url!r}. Canvas needs https for a real install.")
        if public_url.endswith("/"):
            warnings.append(
                "LTI_PUBLIC_URL ends with a slash, so the redirect URIs built from it have "
                "a double slash, which Canvas rejects as unregistered. Remove the slash."
            )
    for name in ("lti_issuer", "lti_client_id", "lti_deployment_id", "lti_auth_login_url", "lti_jwks_url"):
        if not _text(settings, name):
            errors.append(f"{name.upper()} is not set, so Canvas launches cannot be checked.")

    private = Path(_text(settings, "lti_private_key_path") or "/app/keys/lti_private.pem")
    if not private.exists():
        errors.append(
            f"There is no LTI private key at {private}. Make the key pair with "
            "`bash scripts/generate_lti_keys.sh`."
        )
    elif not os.access(private, os.R_OK):
        errors.append(
            f"The LTI private key at {private} cannot be read by this user (uid {os.getuid()}). "
            "The container runs as uid 10001: on the host, run "
            "`sudo chown 10001 keys/lti_private.pem`."
        )

    if not _text(settings, "canvas_api_url"):
        errors.append("CANVAS_API_URL is not set. It is your Canvas address, such as https://yourschool.instructure.com.")
    from connector.origins import trusted_origins

    if not trusted_origins():
        errors.append(
            "No trusted origins. Set CANVAS_API_URL (or CANVAS_ALLOWED_ORIGINS) and "
            "LTI_PUBLIC_URL; until then every publish, convert and approve is refused."
        )
    admin_key = _text(settings, "lti_admin_client_id")
    if bool(admin_key) != bool(_text(settings, "lti_admin_deployment_id")):
        errors.append("LTI_ADMIN_CLIENT_ID and LTI_ADMIN_DEPLOYMENT_ID go together; set both.")
    elif admin_key and admin_key == _text(settings, "lti_client_id"):
        errors.append("LTI_ADMIN_CLIENT_ID is the course key's client ID; the admin key is a key of its own.")
    oauth_id = _text(settings, "canvas_oauth_client_id")
    oauth_secret = _secret(settings.canvas_oauth_client_secret)
    if bool(oauth_id) != bool(oauth_secret):
        errors.append("CANVAS_OAUTH_CLIENT_ID and CANVAS_OAUTH_CLIENT_SECRET go together; set both.")
    elif not oauth_id:
        warnings.append(
            "Canvas OAuth is not set up. Launches work, but nothing is converted or "
            "published: the connector reads and writes Canvas as the instructor."
        )
    if settings.multi_campus:
        print("INFO: MULTI_CAMPUS is on: other campuses can join by invite.")
        if not _text(settings, "campus_name"):
            warnings.append(
                "CAMPUS_NAME is not set. Other campuses' invites, registration pages and "
                "disclaimers name the campus that runs the service by it."
            )

    _report()
    return 1 if errors else 0


def _check_conversion_service() -> None:
    """Is Iris reachable, open, and taking our token? (Skip with --offline.)"""
    import asyncio

    from connector.conversion import ConversionError, get_conversion_service

    async def probe() -> None:
        service = get_conversion_service()
        name = service.display_name
        health = await service.health()
        why = "; ".join(health.reasons)
        if not health.reachable:
            errors.append(
                f"{name} is not reachable at {service.base_url}: {why}. Start {name} or fix "
                "IRIS_API_BASE_URL (inside Docker, localhost is the connector's own container)."
            )
            return
        if not health.recognized:
            warnings.append(f"{service.base_url} answered its health check, but not as {name}.")
        if not health.ready:
            warnings.append(f"{name} at {service.base_url} is not ready: {why}")
        try:
            if await service.allows_anonymous():
                if not service.is_public:
                    errors.append(
                        f"{name} at {service.base_url} answers without a token. Set one there and "
                        f"here, and restart it. {service.credentials_hint}"
                    )
            else:
                await service.check_credentials()
        except ConversionError as exc:
            if exc.is_auth_failure:
                errors.append(f"{name} refuses our token. {service.credentials_hint}")
            else:
                warnings.append(f"The {name} token check failed: {exc.message}")
        try:
            capabilities = await service.capabilities(use_cache=False)
            pages = capabilities.max_pages or "unlimited"
            print(
                f"INFO: {name} {health.version or '?'} at {service.base_url}: "
                f"{pages} pages per session, tagged PDF {'on' if capabilities.tagged_pdf else 'off'}."
            )
        except ConversionError as exc:
            warnings.append(f"Could not read {name}'s limits: {exc.message}")

    asyncio.run(probe())


def _report() -> None:
    for msg in warnings:
        print(f"WARN: {msg}")
    for msg in errors:
        print(f"FAIL: {msg}", file=sys.stderr)
    if errors:
        print(f"\npreflight: {len(errors)} problem(s) to fix before starting.", file=sys.stderr)
    else:
        suffix = f" ({len(warnings)} warning(s))" if warnings else ""
        print(f"preflight: the configuration looks usable{suffix}.")


if __name__ == "__main__":
    raise SystemExit(main())
