"""Connector configuration, read from the environment or ``.env``.

``iris_*`` settings point at Equalify Iris, ``privacy_check_*`` control the
check that runs before a document goes there, and ``lti_*`` / ``canvas_*``
cover Canvas (LTI 1.3 and the REST API).
"""

from __future__ import annotations

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# The public Iris the Equalify team runs at the University of Illinois Chicago,
# and the default. It needs no token, and anyone can read what it converted.
PUBLIC_IRIS_URL = "https://iris.equalify.uic.edu"


class Settings(BaseSettings):
    """Connector settings from environment variables."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Equalify Iris, the conversion service
    iris_api_base_url: str = Field(
        default=PUBLIC_IRIS_URL,
        description=(
            "Base URL of the Equalify Iris deployment (without /v1). The "
            "connector creates sessions, polls them, and fetches their HTML here. "
            "The default is the public Iris at UIC; point it at an Iris of your "
            "own, with IRIS_API_TOKEN, to keep documents private."
        ),
    )
    iris_api_token: SecretStr | None = Field(
        default=None,
        description=(
            "Iris's shared secret (its server.api_token), sent as "
            "'Authorization: Bearer <token>'. Leave unset only for an Iris that "
            "nothing else can reach: an open Iris lists every session it holds."
        ),
    )
    iris_poll_seconds: int = Field(
        ge=5, le=600, default=30,
        description="How often the bridge polls Iris for session status.",
    )
    iris_request_timeout_seconds: float = Field(
        ge=1, le=600, default=30,
        description="Timeout for ordinary Iris API calls (status, output, close).",
    )
    iris_upload_timeout_seconds: float = Field(
        ge=10, le=3600, default=300,
        description=(
            "Timeout for creating a session. Iris rasterizes the PDF before it "
            "answers, so a 25-page upload can take a minute on a small box."
        ),
    )
    iris_max_pages_per_session: int = Field(
        ge=0, le=1000, default=0,
        description=(
            "Pages per Iris session. Longer PDFs are split into parts of this "
            "size and stitched back together. 0 uses the page cap the Iris "
            "deployment publishes at GET /v1/limits (25 today)."
        ),
    )
    iris_max_document_pages: int = Field(
        ge=0, le=100_000, default=300,
        description=(
            "Largest document the watcher will send to Iris, in pages. Iris "
            "prices by the page, so this is a cost guard. 0 = no limit."
        ),
    )
    iris_close_sessions_on_approve: bool = Field(
        default=False,
        description=(
            "Close the Iris session(s) when faculty approve a document they did "
            "not edit, telling Iris a human accepted its output. Off by default: "
            "on close Iris copies a page image and its accepted HTML per agent "
            "into its regression fixtures (the newest five per agent), which "
            "session retention does not delete, and the connector never uses "
            "the feedback loop those fixtures exist to protect. Edited "
            "documents are never closed, because Iris's output was not what "
            "was accepted."
        ),
    )
    iris_tagged_pdf: bool = Field(
        default=True,
        description=(
            "Serve the 'Searchable PDF' format as Iris's tagged PDF: the original "
            "file, page for page, with a structure tree and a text layer built "
            "from Iris's HTML. Needs an Iris that runs equalify-iris-pdf (GET "
            "/v1/limits answers tagged_pdf: true). When this is off, when Iris "
            "cannot tag a document, or when faculty edited the document (Iris "
            "cannot see their edits), the connector renders its own PDF."
        ),
    )
    iris_tagged_pdf_timeout_seconds: float = Field(
        ge=30, le=1800, default=330,
        description=(
            "How long to wait for Iris to tag one part. Iris gives its tagger "
            "300 seconds by default (tagged_pdf.timeout_seconds)."
        ),
    )
    iris_tagged_pdf_dir: str = Field(
        default="/app/data/tagged-pdf",
        description=(
            "Where the connector keeps the tagged PDFs Iris made, so each is "
            "made once and outlives Iris's session retention. "
            "docker-compose.yml mounts a volume here. Empty: keep none, and "
            "ask Iris every time."
        ),
    )
    iris_estimated_cost_per_page_cents: int = Field(
        ge=0, le=10_000, default=11,
        description=(
            "Pre-flight cost estimate per page for the spend cap. Iris documents "
            "about 10.7 cents a page for its suggested model setup."
        ),
    )
    # Optional prices for turning Iris's token counts into a cost per job.
    # Iris reports tokens, not dollars; leave these at 0 to record tokens
    # only. One set of rates is approximate when Iris uses several models.
    iris_price_input_per_mtok_usd: float = Field(ge=0, default=0.0)
    iris_price_output_per_mtok_usd: float = Field(ge=0, default=0.0)
    iris_price_cache_read_per_mtok_usd: float = Field(ge=0, default=0.0)
    iris_price_cache_write_per_mtok_usd: float = Field(ge=0, default=0.0)

    # Privacy check before a document goes to Iris (canvas/privacy_check.py)
    privacy_check: bool = Field(
        default=True,
        description=(
            "Check each PDF for personal information (Social Security, card and "
            "student ID numbers, dates of birth, lists of emails or phone numbers) "
            "before it goes to Iris, and hold a document with any of it for an "
            "instructor's decision."
        ),
    )
    privacy_check_list_size: int = Field(
        ge=2, le=1000, default=15,
        description=(
            "How many different email addresses, or phone numbers, in one "
            "document count as a roster or contact list."
        ),
    )
    privacy_check_ocr_pages: int = Field(
        ge=0, le=5000, default=30,
        description=(
            "Most pages per document read with OCR (Tesseract) because they have "
            "no text. Pages past this are not checked. 0 turns OCR off."
        ),
    )
    privacy_check_hold_unchecked: bool = Field(
        default=False,
        description=(
            "Also hold a document for a decision when some of its scanned pages "
            "could not be checked (OCR off, missing or past the page limit)."
        ),
    )

    # Runtime
    log_level: str = Field(default="INFO", description="Log level (DEBUG, INFO, WARNING, ERROR).")
    environment: str = Field(
        default="production",
        description=(
            "'production' or 'dev'. Production refuses to start without the two "
            "secrets below and refuses requests from origins it cannot vouch for."
        ),
    )

    # Secrets. Generate both with ``python -m connector.tools.generate_keys``.
    token_encryption_key: SecretStr | None = Field(
        default=None,
        description=(
            "Encrypts the instructors' Canvas tokens kept in Redis. Changing it "
            "makes every stored token unreadable, so instructors authorize again."
        ),
    )
    csrf_secret_key: SecretStr | None = Field(
        default=None,
        description="Signs the CSRF token every state-changing request carries.",
    )

    # Redis: all connector state, under ``eq-pdf:`` (connector/canvas/tenant.py)
    redis_url: str = Field(
        default="redis://redis:6379/0",
        description="Redis URL for Canvas-side state and LTI session storage.",
    )
    redis_max_connections: int = Field(
        ge=1, le=1000, default=10,
        description="Maximum connections in the Redis client pool.",
    )

    # LTI 1.3
    lti_enabled: bool = Field(default=False, description="Enable LTI endpoints and Canvas workers.")
    lti_issuer: str | None = Field(
        default=None, description="Canvas issuer URL, such as https://canvas.instructure.com."
    )
    lti_client_id: str | None = Field(default=None, description="Canvas Developer Key client_id.")
    lti_deployment_id: str | None = Field(default=None, description="Canvas deployment_id.")
    lti_admin_client_id: str = Field(
        default="",
        description=(
            "Client ID of the admin LTI key, whose only link is Equalify Iris in the "
            "root account's Admin menu (/lti/admin-config.json). Blank: no admin key."
        ),
    )
    lti_admin_deployment_id: str = Field(
        default="", description="Deployment ID of the admin key's install in the root account."
    )
    lti_auth_login_url: str | None = Field(
        default=None, description="Canvas OIDC authorize_redirect endpoint."
    )
    lti_jwks_url: str | None = Field(default=None, description="Canvas JWKS endpoint.")
    lti_private_key_path: str = Field(
        default="/app/keys/lti_private.pem", description="Path to LTI signing private key."
    )
    lti_public_key_path: str = Field(
        default="/app/keys/lti_public.pem", description="Path to LTI signing public key."
    )
    lti_state_ttl_seconds: int = Field(
        ge=60, le=3600, default=600, description="OIDC state nonce TTL (seconds)."
    )
    lti_public_url: str | None = Field(
        default=None,
        description="Public origin of this tool (used in LTI tool config and notification deep links).",
    )
    lti_state_check: bool = Field(
        default=True,
        description=(
            "Tie each LTI launch to the browser that started it: a state cookie "
            "set at login, or Canvas platform storage when that cookie is blocked."
        ),
    )
    lti_accept_canvas_beta_test: bool = Field(
        default=True,
        description=(
            "When LTI_ISSUER is Canvas Cloud production, also accept launches from "
            "Canvas beta and test, with their own sso.beta/sso.test endpoints."
        ),
    )
    tool_admins: str = Field(
        default="",
        description=(
            "Canvas user IDs, separated by commas, of people who may open the admin page "
            "besides root account administrators. More people can be added on the page "
            "itself, by login ID or Canvas user ID."
        ),
    )
    # Campuses (connector/campus)
    multi_campus: bool = Field(
        default=False,
        description=(
            "Serve other campuses' Canvas too, besides the one this file describes. "
            "They join by an invite link and Canvas's Dynamic Registration, and each "
            "campus's data is kept apart from every other's."
        ),
    )
    campus_name: str = Field(
        default="",
        description=(
            "This campus's name, as the admin pages show it. With MULTI_CAMPUS on, other "
            "campuses' pages name it as the campus that runs the service."
        ),
    )
    service_operators: str = Field(
        default="",
        description=(
            "Canvas user IDs on this campus, separated by commas, of the people who run the "
            "service for every campus: they invite campuses and can pause one, cap its "
            "spending or give it an Iris of its own. Blank: the people in TOOL_ADMINS."
        ),
    )
    campus_invite_days: int = Field(
        ge=1, le=90, default=14, description="Days an invite link to join works.",
    )
    canvas_check_availability: bool = Field(
        default=True,
        description=(
            "Work only in courses where Canvas makes this app available: before "
            "scanning a course, check that Canvas lists the app's course navigation "
            "tab there (asked again every ten minutes)."
        ),
    )

    # Canvas LMS
    canvas_tenant: str = Field(
        default="default",
        description=(
            "Namespace for this deployment's Redis keys. 'default' keeps them under "
            "``eq-pdf:``; any other value moves them under ``eq-pdf:t:{tenant}:``, so "
            "two deployments can share one Redis."
        ),
    )
    canvas_api_url: str | None = Field(default=None, description="Canvas instance base URL.")
    canvas_api_token: SecretStr | None = Field(
        default=None,
        description="Canvas API token (fallback when not using per-instructor OAuth).",
    )
    canvas_watched_courses: str = Field(
        default="", description="Comma-separated Canvas course ids the watcher polls."
    )
    canvas_oauth_client_id: str = Field(
        default="",
        description=(
            "Canvas API Key (non-LTI Developer Key) client_id for the user-OAuth2 "
            "flow. Required because LTI 1.3 keys are not accepted by Canvas's "
            "/login/oauth2/auth endpoint."
        ),
    )
    canvas_oauth_client_secret: SecretStr | None = Field(
        default=None,
        description="Secret for the user-OAuth API Key.",
    )
    canvas_allowed_origins: str = Field(
        default="",
        description="Comma-separated Canvas origins allowed to call panorama endpoints.",
    )
    consent_extra_frame_ancestors: str = Field(
        default="",
        description=(
            "Comma-separated extra origins allowed to frame the tool's pages, "
            "added to the Canvas origins taken from CANVAS_API_URL (production, "
            "beta and test). Needed when Canvas runs on its own domain, such as "
            "'https://canvas.example.edu'. A missing origin shows as a blank "
            "page inside Canvas."
        ),
    )
    canvas_poll_seconds: int = Field(
        ge=15, le=3600, default=60, description="Canvas file poll interval (seconds)."
    )

    # Per-course monthly spend cap on conversions. 0 means no cap.
    canvas_monthly_spend_cap_usd_default: int = Field(
        ge=0, le=100_000, default=0,
        description="Default monthly AI-API spend cap in USD per Canvas course (0=unlimited).",
    )
    canvas_monthly_spend_cap_overrides: str = Field(
        default="",
        description='JSON map of course id to cap in dollars, such as \'{"12345": 250}\'.',
    )

    # What gets converted
    #
    # New uploads and the drop folder (a PDF faculty copy there) are converted
    # in any course the connector works in. Converting the PDFs a course
    # already had needs someone to turn it on for that course
    # (state.set_course_enabled): a one-time disclaimer should not authorize
    # sending everything a faculty member ever uploaded.
    canvas_require_course_optin: bool = Field(
        default=True,
        description=(
            "Converting the PDFs a course already had needs it turned on for "
            "that course. False converts every PDF in every course the "
            "connector works in."
        ),
    )
    canvas_convert_new_uploads: bool = Field(
        default=True,
        description=(
            "Convert each PDF uploaded to a course's Files once the watcher works in that "
            "course, without the course-wide switch. PDFs already there before its first scan "
            "are left alone, unless the course-wide switch is on or one is copied into the "
            "drop folder."
        ),
    )
    canvas_drop_folder_name: str = Field(
        default="Iris - Convert to Accessible",
        description=(
            "Course Files folder that faculty copy PDFs into to have them "
            "converted. Created when first needed. Keep it ASCII: Canvas folder "
            "names appear in URLs."
        ),
    )

    # Canvas rejects page bodies over 511,999 characters (HTTP 400, "is too
    # long"). The default leaves room under that; at about 1.8 KB of HTML a
    # page it fits some 220 pages.
    canvas_page_inline_max_chars: int = Field(
        ge=0, le=511_999, default=400_000,
        description=(
            "Longest document HTML written into the Canvas page itself. A longer "
            "one gets a page that links to the connector's copy. 0 always links."
        ),
    )

    # Canvas-side data retention. 0 disables purging.
    canvas_job_retention_days: int = Field(
        ge=0, le=3650, default=90,
        description="Days to retain Canvas job records in Redis (0=keep forever).",
    )
    canvas_audit_retention_days: int = Field(
        ge=0, le=3650, default=365,
        description="Days to retain approval-audit events in Redis (0=keep forever).",
    )
    canvas_stale_job_max_age_seconds: int = Field(
        ge=300, le=86400, default=3600,
        description="A conversion Iris shows no sign of working on for this long is marked as failed.",
    )
    canvas_stale_sweep_every_ticks: int = Field(
        ge=1, le=1000, default=5,
        description="Look for stuck conversions every N watcher passes.",
    )
    canvas_retention_sweep_every_ticks: int = Field(
        ge=1, le=10080, default=240,
        description="Run the retention sweep every N watcher ticks (~4h at the 60s default poll).",
    )


settings = Settings()
