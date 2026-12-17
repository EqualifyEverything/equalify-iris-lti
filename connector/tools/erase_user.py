"""Erase one user's personal data from the connector's Redis.

Covers the data the connector itself holds, for a GDPR Article 17 erasure
request or a FERPA records request. Iris keeps its own copy of each session
(pages and HTML) until its ``storage.session_retention_days`` runs out and
has no delete endpoint, so the tool prints those session ids for removal on
the Iris host.

A user id is one campus's (an LTI ``sub`` from its Canvas), so the tool
works on one campus: the home campus unless ``--campus`` names another.

Deleted:

  * The user's encrypted OAuth tokens
    (``lti:user-token:{platform}:<user_id>``).
  * The user's consent record (``canvas:consent:<user_id>``).
  * Every LTI session of the campus whose ``user_id`` matches.
  * Every job whose ``canvas_user_id`` matches, with its score cache,
    edited HTML and stored document.

Left alone: the per-course processed-file markers. They hold no user
identity, and removing them would make the watcher pick the files up again.

Pseudonymized: the user's entries in the approval and consent audit logs.
The id is replaced with a hash of the id and a server secret, so the record
of who did what survives without naming the user.

Usage::

    docker compose exec connector python -m connector.tools.erase_user \\
        --user-id '<LTI sub of the user>' [--campus <slug>]

Without ``--commit`` it is a dry run that reports what would change. Both
modes write an ``operator_action`` audit line. Running it again after a
commit finds nothing to do.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
from typing import Any

from ..campus.scope import current, using
from ..campus.store import get_campus
from ..canvas.audit import emit_operator_action
from ..canvas.state import (
    APPROVAL_AUDIT_KEY,
    CONSENT_AUDIT_KEY,
    CONSENT_KEY,
    content_keys,
    forget_job_files,
    forget_job_pointers,
    job_from_dict,
)
from ..canvas.tenant import HOME, ck, tk
from ..dependencies import get_redis_client


def _pseudonymize(user_id: str) -> str:
    """Replace a user id with a stable hash.

    The hash is keyed with ``TOKEN_ENCRYPTION_KEY``, the secret that also
    encrypts OAuth tokens, so the same user always gets the same pseudonym
    and their audit entries still group together. Rotating the key breaks
    that link for good.
    """
    pepper = os.environ.get("TOKEN_ENCRYPTION_KEY", "") or os.environ.get(
        "CSRF_SECRET_KEY", ""
    )
    blob = (user_id + "|" + pepper).encode("utf-8")
    return "erased:" + hashlib.sha256(blob).hexdigest()[:16]


async def _scan_keys(redis: Any, pattern: str) -> list[str]:
    keys: list[str] = []
    cursor = 0
    while True:
        cursor, batch = await redis.scan(cursor=cursor, match=pattern, count=200)
        for k in batch:
            keys.append(k.decode() if isinstance(k, (bytes, bytearray)) else str(k))
        if cursor == 0:
            return keys


async def _erase(redis: Any, user_id: str, *, commit: bool) -> dict[str, Any]:
    """Walk Redis, count what would change, and apply if ``commit``."""
    counts: dict[str, Any] = {
        "user_tokens_deleted": 0,
        "consent_records_deleted": 0,
        "sessions_deleted": 0,
        "jobs_deleted": 0,
        "edited_html_deleted": 0,
        "score_cache_deleted": 0,
        "approval_audit_pseudonymized": 0,
        "consent_audit_pseudonymized": 0,
        # Iris keeps its own copy of each session (no delete endpoint), so
        # the operator gets the ids to remove on the Iris host.
        "iris_sessions": [],
    }
    pseudonym = _pseudonymize(user_id)

    # OAuth tokens: one key per platform and user, ending in the user id.
    for k in await _scan_keys(redis, ck("lti:user-token:*:{user}").format(user=user_id)):
        counts["user_tokens_deleted"] += 1
        if commit:
            await redis.delete(k)

    consent_key = CONSENT_KEY.format(user_id=user_id)
    if await redis.exists(consent_key):
        counts["consent_records_deleted"] = 1
        if commit:
            await redis.delete(consent_key)

    # Sessions are keyed by session id, so read each one and check its
    # campus and ``user_id``.
    campus = current().slug
    for k in await _scan_keys(redis, tk("canvas:session:*")):
        raw = await redis.get(k)
        if raw is None:
            continue
        try:
            text = raw.decode() if isinstance(raw, (bytes, bytearray)) else str(raw)
            data = json.loads(text)
        except (UnicodeDecodeError, ValueError):
            continue
        if data.get("user_id") == user_id and (data.get("campus") or HOME) == campus:
            counts["sessions_deleted"] += 1
            if commit:
                await redis.delete(k)

    # Jobs: the same check, on ``canvas_user_id``.
    for k in await _scan_keys(redis, ck("canvas:job:*").format()):
        raw = await redis.get(k)
        if raw is None:
            continue
        try:
            text = raw.decode() if isinstance(raw, (bytes, bytearray)) else str(raw)
            data = json.loads(text)
        except (UnicodeDecodeError, ValueError):
            continue
        if data.get("canvas_user_id") != user_id:
            continue
        counts["jobs_deleted"] += 1
        for part in data.get("iris_parts") or []:
            sid = part.get("session_id") if isinstance(part, dict) else None
            if sid:
                counts["iris_sessions"].append(str(sid))
        if commit:
            await redis.delete(k)
            # And the score cache and any edited HTML.
            jid = data.get("reflow_job_id")
            if jid:
                cache_key = ck("canvas:score:{job_id}").format(job_id=jid)
                edited_key = ck("canvas:edited:{job_id}").format(job_id=jid)
                if await redis.exists(cache_key):
                    counts["score_cache_deleted"] += 1
                    await redis.delete(cache_key)
                if await redis.exists(edited_key):
                    counts["edited_html_deleted"] += 1
                    await redis.delete(edited_key)
                # The converted document the connector stores itself, and
                # the pointers that would alias a re-upload onto this job.
                for content_key in content_keys(jid):
                    await redis.delete(content_key)
                forget_job_files(jid)
                try:
                    await forget_job_pointers(redis, job_from_dict(data))
                except Exception:  # erasure goes on regardless
                    pass

    # Audit logs: pseudonymize rather than delete, so the history of who
    # did what stays intact.
    for list_key, count_key in (
        (APPROVAL_AUDIT_KEY.format(), "approval_audit_pseudonymized"),
        (CONSENT_AUDIT_KEY.format(), "consent_audit_pseudonymized"),
    ):
        raw_list = await redis.lrange(list_key, 0, -1)
        if not raw_list:
            continue
        keepers: list[str] = []
        changed = False
        for item in raw_list:
            try:
                text = item.decode() if isinstance(item, (bytes, bytearray)) else str(item)
                data = json.loads(text)
            except (UnicodeDecodeError, ValueError):
                keepers.append(item if isinstance(item, str) else item.decode("utf-8", "replace"))
                continue
            replaced = False
            for field in ("actor_user_id", "user_id"):
                if data.get(field) == user_id:
                    data[field] = pseudonym
                    replaced = True
            if replaced:
                changed = True
                counts[count_key] += 1
            keepers.append(json.dumps(data))
        if commit and changed:
            async with redis.pipeline(transaction=True) as pipe:
                pipe.delete(list_key)
                if keepers:
                    pipe.rpush(list_key, *keepers)
                await pipe.execute()

    return counts


async def _main(args: argparse.Namespace) -> int:
    redis = await anext(get_redis_client())
    campus = await get_campus(redis, args.campus)
    if campus is None:
        print(f"No campus {args.campus!r}.")
        return 2
    print(
        f"{'DRY RUN' if not args.commit else 'COMMIT'}: scanning Redis for user {args.user_id!r} "
        f"on campus {campus.slug!r}..."
    )
    emit_operator_action(
        "erase_user.start",
        target_user=args.user_id,
        campus=campus.slug,
        commit=bool(args.commit),
    )
    async with using(redis, campus):
        counts = await _erase(redis, args.user_id, commit=args.commit)
    for k, v in counts.items():
        if k != "iris_sessions":
            print(f"  {k}: {v}")
    if counts["iris_sessions"]:
        print(
            "\nIris keeps its own copy of these conversions until its "
            "storage.session_retention_days deletes them. To erase them now, "
            "delete data/sessions/<id>/ and data/tmp/<id>/ on the Iris host for:"
        )
        for sid in counts["iris_sessions"]:
            print(f"  {sid}")
    emit_operator_action(
        "erase_user.end",
        target_user=args.user_id,
        campus=campus.slug,
        commit=bool(args.commit),
        **counts,
    )
    if not args.commit:
        print(
            "\nDry run: nothing changed. Re-run with --commit to apply. "
            "Erasure cannot be undone without restoring from a backup."
        )
    return 0


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--user-id",
        required=True,
        help="Canvas user_id (LTI ``sub``) of the user to erase.",
    )
    p.add_argument(
        "--campus",
        default=HOME,
        help="The campus the user is on, by its slug (default: the home campus).",
    )
    p.add_argument(
        "--commit",
        action="store_true",
        help="Make the changes. Without it the tool only reports what it would do.",
    )
    sys.exit(asyncio.run(_main(p.parse_args())))


if __name__ == "__main__":
    main()
