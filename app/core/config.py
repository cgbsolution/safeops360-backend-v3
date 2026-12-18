from functools import lru_cache

from dotenv import load_dotenv
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# Load `.env` into the process environment as early as possible (import-time).
# pydantic-settings reads `.env` into the Settings object, but several
# best-effort integrations (SMTP email, SMS providers) read raw `os.getenv`.
# Without this, those credentials never reach `os.getenv` and delivery is
# silently skipped even when `.env` is fully configured. `override=False`
# keeps real OS env vars (prod/containers) authoritative over `.env`.
load_dotenv(override=False)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)

    app_env: str = "development"
    log_level: str = "INFO"

    database_url: str
    database_url_sync: str | None = None
    # SQLAlchemy pool per worker (app/core/db.py). Lower both on a shared database server.
    db_pool_size: int = 10
    db_max_overflow: int = 20

    jwt_secret: str = Field(..., min_length=16)
    jwt_algorithm: str = "HS256"
    access_token_ttl_minutes: int = 720

    supabase_url: str | None = None
    supabase_service_role_key: str | None = None
    supabase_incident_bucket: str = "incident-attachments"

    # Azure Blob Storage. When AZURE_STORAGE_ACCOUNT + AZURE_STORAGE_ACCOUNT_KEY are both set, every
    # file goes to this container instead of Supabase Storage (app/services/storage.py).
    azure_storage_account: str | None = None
    azure_storage_account_key: str | None = None
    azure_storage_container: str = "attachments"
    # This backend's public https address. With Azure Blob the browser uploads through
    # PUT {backend_public_url}/api/storage/upload, so the upload link needs it.
    backend_public_url: str | None = None

    cors_origins: str = "http://localhost:3000"

    # ── Module Entitlement & Licensing System ──────────────────────────────
    # Path to the signed .lic file. Offline-validated locally; no phone-home.
    # When unset, the validator looks for `licence.lic` in the backend root.
    # NOTE: this only tells the app WHERE the licence is — it can never GRANT
    # entitlements. Only the signed licence does (build prompt §5.3).
    licence_file_path: str | None = None
    # Alternative to the file: the full signed licence token, supplied via the
    # LICENCE_TOKEN env var. Robust for cloud/container backends with an
    # ephemeral filesystem (Vercel/Dokploy) where an uploaded file wouldn't
    # survive a restart. The file (if present) takes precedence.
    licence_token: str | None = None
    # Days before expiry that flip the status to EXPIRING_SOON (banner window).
    licence_warn_days: int = 14
    # Re-validate the licence on this cadence (seconds). Catches expiry roll-over
    # and clock-tamper between boots without a restart.
    licence_recheck_seconds: int = 3600
    # The organisation's Super Admin — the one account that decides which
    # modules and screens the organisation uses (Organisation → Modules).
    # Authority normally comes from the SUPER_ADMIN role / ORGANISATION.MODULES
    # grant; this email is the break-glass path so an RBAC edit or reseed can
    # never leave the organisation with nobody able to reach that screen.
    # Must match SUPER_ADMIN_EMAIL on the Next.js side.
    super_admin_email: str = "info@cgbindia.com"
    # P2-1 background scheduler. Default off (opt-in) so a shared dev DB isn't
    # mutated by interval jobs; on-prem deployments set SCHEDULER_ENABLED=true.
    scheduler_enabled: bool = False
    # Comma-separated job ids to run (see scheduler.JOBS); empty runs every job.
    # Lets an instance run only the analytics recomputes — e.g.
    # "signal_engine_scan,observation_weekly_insights,scorecard_rollup" — without
    # the reminder / escalation / digest jobs that message users.
    scheduler_jobs: str = ""

    # ─── PTW closed-loop: FLRA policy ────────────────────────────────────
    # FLRA is an optional sub-flow per permit (closed-loop rebuild). Instance-
    # level config matches the per-customer-instance deployment model:
    #   PTW_FLRA_REQUIRED_DEFAULT=true       → every permit requires an FLRA
    #   PTW_FLRA_REQUIRED_TYPES=HOT_WORK,CONFINED_SPACE
    #                                        → only these types require it
    # The resolved value is snapshotted onto Permit.flraRequired at creation.
    ptw_flra_required_default: bool = False
    ptw_flra_required_types: str = ""

    def ptw_flra_required_for(self, permit_type: str) -> bool:
        types = {t.strip().upper() for t in self.ptw_flra_required_types.split(",") if t.strip()}
        if types:
            return permit_type.upper() in types
        return self.ptw_flra_required_default

    # Security: echo the password-reset OTP back in the forgot-password response
    # for QA when there is no email gateway. OFF by default and must be opted in
    # explicitly — so even a misconfigured APP_ENV can never leak an OTP. Never
    # enable in any internet-reachable environment.
    expose_dev_otp: bool = False

    # ── Email (SMTP) ────────────────────────────────────────────────────────
    # Typed access to the same values `.env` exposes. The best-effort email
    # sender prefers these (falls back to os.getenv for backwards-compat).
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_pass: str | None = None
    email_from: str | None = None

    # ── Signal Engine narrative layer ────────────────────────────────────
    # OFF by default, and that default is the product decision, not a
    # placeholder. SafeOps360 is deployed on-premise into airgapped client
    # sites, so the DEFAULT deployment has no route to an LLM API at all.
    # Signal detection is therefore fully deterministic and this flag can only
    # ever REWRITE a narrative that has already been computed — it can never be
    # required to produce one. Every rule ships a complete, client-presentable
    # `narrativeTemplate`; `narrativeLLM` is an optional second column that the
    # UI prefers when present and ignores when absent.
    #
    # Turning this on without `anthropic_api_key` is a no-op, not an error: an
    # operator who flips a flag must not take the nightly scan down with it.
    signal_narrative_llm_enabled: bool = False

    # ── Air-gapped deployment ─────────────────────────────────────────────
    # True on sites with no route to any external model provider. The licence's
    # `deploymentMode` (ON_PREM | CLOUD) does NOT imply this — some on-prem
    # sites have internet — so it is its own switch. The licence can also set
    # it (`featureFlags.airgapped`); either source being true wins. SafeOps
    # Vision never constructs its enrichment client when this is on
    # (docs/vision/VISION_DECISIONS.md, A3).
    airgapped: bool = False

    # AI agents (Anthropic Claude). Optional — when unset, the
    # workflow-rule agents (Pattern A: triage / lessons) log a warning
    # and fall through gracefully so the workflow keeps working. The
    # user-initiated agent platform (Pattern B) cannot proceed without
    # the key and surfaces an ERRORED invocation if it's missing.
    anthropic_api_key: str | None = None
    # Default model for Pattern A agents.
    anthropic_model: str = "claude-haiku-4-5-20251001"
    # Escalation model used by Pattern B agents when low confidence or
    # explicit user request triggers a deeper analysis. Configured at
    # the agent level (Agent.escalationModelId), but this acts as the
    # platform-wide hint for newly-seeded agents.
    anthropic_escalation_model: str = "claude-opus-4-7"
    # JSL paper permits: a second, focused read of only the dates and times (ptw_formats/jsl_dates.py).
    # The main read (anthropic_model) got 23 of 26 handwritten papers' validity wrong (2026-12-17).
    # Empty model = no second read (the main read's dates are used, still with the clock rules).
    ptw_scan_dates_model: str = "claude-opus-5-5"
    ptw_scan_dates_effort: str = "medium"
    # JSL paper permits: the main read (tick boxes, names, persons, both sides; ptw_formats/jsl_scan.py).
    # anthropic_model (Haiku 4.5) read paper 6869's tick boxes as Yes / Done nearly everywhere (2026-12-17).
    # With this model the photos are first sorted (front / back) and turned upright, and go enlarged.
    # Empty model = the old read: anthropic_model, photos as sent, no sorting.
    ptw_scan_jsl_model: str = "claude-opus-5-5"
    ptw_scan_jsl_effort: str = "medium"
    # Tool-loop iteration cap and per-turn output cap for Pattern B
    # agents. Surface here so the operations dashboard can tune them
    # without code edits.
    agent_max_tool_iterations: int = 8
    agent_max_tokens_per_turn: int = 16000
    # Industry the agents' benchmark tool assumes when the model doesn't name
    # one: STEEL, CEMENT, CHEMICALS, REFINERY or GENERAL. Set per deployment.
    agent_industry_context: str = "STEEL"

    # ── SafeOps Copilot (conversational assistant, /api/copilot/chat) ──
    # The model here only seeds the SAFEOPS_COPILOT Agent row on first use;
    # after that Configuration → Agents (Agent.primaryModelId) is the source
    # of truth, so admins can switch model without a redeploy.
    copilot_enabled: bool = True
    copilot_model: str = "claude-opus-5-5"
    # output_config.effort for models that support it (low|medium|high|xhigh|max).
    copilot_effort: str = "medium"
    copilot_max_tokens: int = 16000
    # Model round-trips per user message (each tool batch is one).
    copilot_max_iterations: int = 10
    # Length of one response stream. The turn itself has no time limit: when a
    # stream ends the browser reconnects and carries on. Keep it under the
    # frontend host's function limit (Vercel: 300 s) and any proxy limit (Azure: 230 s).
    copilot_stream_segment_seconds: int = 200
    # Messages per user per hour; seeds Agent.rateLimit on first use.
    copilot_rate_limit_per_hour: int = 60
    # Server-side refusal fallback (fallbacks: "default") on models that offer it.
    copilot_refusal_fallback: bool = True

    @property
    def cors_origins_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() == "production"

    # Driver normalisation. SQLAlchemy picks a dialect from the URL prefix —
    # if the user pastes the bare `postgresql://...` URL from Supabase's
    # connection-string panel, the async engine rejects it because the
    # default psycopg2 dialect is sync-only. We rewrite the prefix so the
    # right driver is always selected.
    @property
    def async_database_url(self) -> str:
        return _force_driver(self.database_url, "asyncpg")

    @property
    def sync_database_url(self) -> str:
        return _force_driver(self.database_url_sync or self.database_url, "psycopg2")


def _force_driver(url: str, driver: str) -> str:
    """Rewrite the URL's driver prefix to match `driver`. Accepts:
      postgres://...                  (legacy Heroku-style)
      postgresql://...                (no driver — SQLAlchemy default)
      postgresql+asyncpg://...
      postgresql+psycopg2://...
    """
    target = f"postgresql+{driver}://"
    url = url.strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql+asyncpg://") or url.startswith("postgresql+psycopg2://"):
        # Replace whatever driver they wrote with the one this caller wants
        rest = url.split("://", 1)[1]
        return target + rest
    if url.startswith("postgresql://"):
        return target + url[len("postgresql://") :]
    return url  # let SQLAlchemy raise if the scheme is something else entirely


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
