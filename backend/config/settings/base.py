"""
Base Django settings for the ABF-FST Digital Respondent Portal backend.

This portal never computes, stores, or displays an ABI score -- see
docs/25_FUTURE_ABI_ENGINE_PHASE4.md and AGENTS.md ground rule 3. Its own
"methodology" (identifier scheme, workflow status machine, QA thresholds) is
config/data-driven per AGENTS.md ground rule 7, never hardcoded here.
"""

from datetime import date, timedelta
from pathlib import Path

import environ

BASE_DIR = Path(__file__).resolve().parent.parent.parent

env = environ.Env()
env_file = BASE_DIR / ".env"
if env_file.exists():
    environ.Env.read_env(str(env_file))

SECRET_KEY = env("DJANGO_SECRET_KEY", default="dev-insecure-secret-key")
DEBUG = env.bool("DJANGO_DEBUG", default=False)
ALLOWED_HOSTS = env.list("DJANGO_ALLOWED_HOSTS", default=["localhost", "127.0.0.1"])

APP_DOMAIN = env("APP_DOMAIN", default="research.agribizframework.com")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "rest_framework_simplejwt",
    "corsheaders",
    "django_filters",
    "drf_spectacular",
    "django_celery_beat",
    "apps.accounts",
    "apps.sampling",
    "apps.contacts",
    "apps.consent",
    "apps.invitations",
    "apps.kobo",
    "apps.messaging",
    "apps.kii",
    "apps.experts",
    "apps.ra",
    "apps.evidence",
    "apps.qa",
    "apps.dashboards",
    "apps.costs",
    "apps.audit",
    "apps.proit",
    "apps.clearance",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "apps.audit.middleware.AuditContextMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# Separate database instance from the sibling ABI project's abi_db -- see
# docs/03_SYSTEM_ARCHITECTURE.md and docs/20_EMBEDDING_WITH_ABI.md.
DATABASES = {
    "default": env.db(
        "DATABASE_URL",
        default="postgres://drp_user:devpassword@localhost:5432/drp_dev",
    )
}

AUTH_USER_MODEL = "accounts.User"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Africa/Harare"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"
# Research data files the web server must never serve: the full Kobo
# submission payloads reconciliation stores for QA. Until 2026-09-14 they
# were written under MEDIA_ROOT, which nginx served publicly at /media/ --
# anyone with a submission's file name could download its answers.
PRIVATE_DATA_ROOT = Path(env("PRIVATE_DATA_ROOT", default=str(BASE_DIR / "private_data")))

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "rest_framework_simplejwt.authentication.JWTAuthentication",
    ),
    # Internal endpoints require an internal Role via explicit permission
    # classes (api/permissions.py); public respondent endpoints use AllowAny
    # but scope every query to the single SampleCase resolved from the
    # invitation token -- see docs/06_API_ARCHITECTURE.md and
    # docs/08_BACKEND_ARCHITECTURE.md "Permissions".
    "DEFAULT_PERMISSION_CLASSES": ("rest_framework.permissions.IsAuthenticated",),
    # SearchFilter backs the ?search= box on the register screens. The
    # registers hold 400 Main + 400 Reserve cases, 90 KII records and 100
    # documents against a page size of 20 -- paging to find one row is not
    # a workable field workflow.
    "DEFAULT_FILTER_BACKENDS": (
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
    ),
    "DEFAULT_PAGINATION_CLASS": "api.pagination.StandardPagination",
    "PAGE_SIZE": 20,
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_THROTTLE_CLASSES": (
        "api.throttling.PerTokenThrottle",
        "rest_framework.throttling.AnonRateThrottle",
    ),
    "DEFAULT_THROTTLE_RATES": {
        # Public token-validation/eligibility/consent endpoints -- blunts
        # token-guessing/enumeration per docs/10_INVITATION_AND_CONSENT.md.
        "anon": "30/minute",
        "invitation_token": "20/minute",
        # Internal sign-in, on its own bucket rather than sharing "anon"
        # with the respondent endpoints (api/throttling.LoginRateThrottle).
        # Still tight enough to blunt password guessing, but a whole
        # research team behind one office IP no longer competes with
        # respondent traffic for the same allowance. Configurable so the
        # rate can be tightened in production without a code change.
        "login": env("LOGIN_THROTTLE_RATE", default="30/minute"),
        # Public respondent journey, per IP (api/throttling.RespondentRateThrottle).
        # Higher than `anon` because respondents on mobile networks share
        # carrier-grade NAT addresses; the per-token limit above still applies.
        "respondent": env("RESPONDENT_THROTTLE_RATE", default="120/minute"),
        # Twilio's delivery reports and incoming messages (api/throttling.TwilioWebhookThrottle): several reports per
        # message sent, from a few Twilio addresses, each signature-checked.
        "twilio_webhook": env("TWILIO_WEBHOOK_THROTTLE_RATE", default="1200/minute"),
        # Twilio fetching a file the study is sending on WhatsApp (api/throttling.WhatsAppMediaThrottle, 2026-11-04).
        "whatsapp_media": env("WHATSAPP_MEDIA_THROTTLE_RATE", default="120/minute"),
    },
    "EXCEPTION_HANDLER": "api.exceptions.drp_exception_handler",
}

SPECTACULAR_SETTINGS = {
    "TITLE": "ABF-FST Digital Respondent Portal API",
    "DESCRIPTION": (
        "Research-operations platform API for the ABF-FST study. Not a "
        "questionnaire engine (KoboToolbox) and not a bankability-scoring "
        "tool (see docs/25_FUTURE_ABI_ENGINE_PHASE4.md)."
    ),
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    # About 40 plain APIViews have no serializer for the schema generator to
    # read. It says so on every schema build -- including each deploy's health
    # check -- which buried real errors in the logs. The docs still render.
    "DISABLE_ERRORS_AND_WARNINGS": True,
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(
        minutes=env.int("JWT_ACCESS_TOKEN_LIFETIME_MINUTES", default=30)
    ),
    "REFRESH_TOKEN_LIFETIME": timedelta(
        days=env.int("JWT_REFRESH_TOKEN_LIFETIME_DAYS", default=7)
    ),
    "SIGNING_KEY": env("JWT_SIGNING_KEY", default=SECRET_KEY),
    "AUTH_HEADER_TYPES": ("Bearer",),
    # Record each sign-in in User.last_login (25-30 Nov 2026). simplejwt leaves it alone by default, so an RA who signed
    # in every day still showed "never signed in" -- and the PI moved a working RA's whole list on that basis.
    "UPDATE_LAST_LOGIN": True,
}

CORS_ALLOWED_ORIGINS = env.list(
    "CORS_ALLOWED_ORIGINS", default=["http://localhost:3000"]
)

# --- Invitation tokens (docs/10_INVITATION_AND_CONSENT.md) -----------------
# Config-driven, not hardcoded, so the PI can tune without a redeploy
# (AGENTS.md ground rule 7).
INVITATION_TOKEN_BYTES = env.int("INVITATION_TOKEN_BYTES", default=32)
INVITATION_TOKEN_EXPIRY_DAYS = env.int("INVITATION_TOKEN_EXPIRY_DAYS", default=14)
# Links of people on a Research Assistant's call list are renewed each night before they run out, so the link the
# person already has keeps working (invitations.renewal, PI request 8 Nov 2026). A renewed link runs for another
# INVITATION_TOKEN_EXPIRY_DAYS. Set INVITATION_AUTO_RENEW=false to stop the nightly run.
INVITATION_AUTO_RENEW = env.bool("INVITATION_AUTO_RENEW", default=True)
INVITATION_RENEW_WITHIN_DAYS = env.float("INVITATION_RENEW_WITHIN_DAYS", default=2)

# --- PROIT (docs: ABF-FST_PROIT_v1.0_Portal_Deployment_Tool) ---------------
# The tool's own status line is "DEPLOYMENT-READY CONTROLLED ADD-ON --
# subject to supervisor/ethics change-control decision", and its
# recommended deployment sequence puts an "Ethics/change-control review"
# step before any soft launch or real respondent use. This flag is the
# actual enforcement of that gate, not just a comment: researchers can
# build and lock pre-profiles against real or synthetic cases regardless,
# but the respondent-facing verification screen never renders -- the
# respondent flow behaves exactly as it did before PROIT existed -- until
# this is explicitly turned on post-approval.
PROIT_ENABLED_FOR_RESPONDENTS = env.bool("PROIT_ENABLED_FOR_RESPONDENTS", default=False)

# --- KoboToolbox integration (docs/11_KOBOTOOLBOX_INTEGRATION.md) ----------
KOBO_API_BASE_URL = env("KOBO_API_BASE_URL", default="https://kf.kobotoolbox.org")
KOBO_API_TOKEN = env("KOBO_API_TOKEN", default="")
KOBO_ASSET_UID = env("KOBO_ASSET_UID", default="")
# The deployed form's public web link, exactly as KoboToolbox shows it on the
# project's "Collect data" page, e.g. https://ee.kobotoolbox.org/x/AbCd1234.
# NOT derivable from KOBO_ASSET_UID: web forms are served by the Enketo host
# (ee.) under their own short form ID, while the asset UID is the 22-character
# project ID used only by the API on kf. Until 2026-09-14 the link was built
# as kf.kobotoolbox.org/x/<asset_uid>, which would have 404'd for every
# respondent even with a correct asset UID configured.
KOBO_FORM_URL = env("KOBO_FORM_URL", default="")
KOBO_WEBHOOK_SHARED_SECRET = env("KOBO_WEBHOOK_SHARED_SECRET", default="")
# The other two main-study forms (read on demand for PDF copies; not reconciled).
KOBO_KII_ASSET_UID = env("KOBO_KII_ASSET_UID", default="")
KOBO_DOCUMENTS_ASSET_UID = env("KOBO_DOCUMENTS_ASSET_UID", default="")
# The PROIT Interview Profile form (deploy/kobo/): the pre-interview facts, the respondent's verification and
# the reconciled values, sent by the portal when a profile is reconciled. Inactive while blank.
KOBO_PROIT_ASSET_UID = env("KOBO_PROIT_ASSET_UID", default="")
KOBO_PROIT_FORM_VERSION = env("KOBO_PROIT_FORM_VERSION", default="")
# The Document, Digital Platform & Media Analysis Tool's public web link
# (same kind of value as KOBO_FORM_URL, a different form). Used to build a
# prefilled coding link from a DocumentRecord (apps/evidence/services.py) so
# a Documentary RA never retypes the DOC-ID -- and a mistyped one can never
# make the coding form land on the wrong record.
KOBO_DOCUMENTS_FORM_URL = env("KOBO_DOCUMENTS_FORM_URL", default="")
# The Main Study KII Guide's public web link. Used the same way, from
# apps/kii/services.py build_kii_coding_url() -- gated on participation
# consent already being GIVEN, since unlike a document this identifies a
# person (docs/13_KII_MODULE.md).
KOBO_KII_FORM_URL = env("KOBO_KII_FORM_URL", default="")
# The ABI expert content-validation questionnaire (apps/experts, 2026-11-08): its KoboToolbox project and web-form
# link, set once the XLSForm in deploy/kobo/ is deployed.
KOBO_EXPERT_ASSET_UID = env("KOBO_EXPERT_ASSET_UID", default="")
KOBO_EXPERT_FORM_URL = env("KOBO_EXPERT_FORM_URL", default="")
KOBO_RECONCILIATION_INTERVAL_MINUTES = env.int(
    "KOBO_RECONCILIATION_INTERVAL_MINUTES", default=15
)

# --- Documentary evidence source files (apps/evidence) ----------------------
# Stored under PRIVATE_DATA_ROOT, never a web-served directory -- downloaded
# only through the permission-checked, audited DocumentFileView. Kept modest
# because the current VPS disk is small (docs/33_GO_LIVE_READINESS.md).
# 60 MB (PI, 24 Oct 2026): annual reports and the Monetary Policy Statement run to 25-55 MB. nginx's
# client_max_body_size on the research host must be at least this.
DOCUMENT_MAX_UPLOAD_MB = env.int("DOCUMENT_MAX_UPLOAD_MB", default=60)
# Documentary-evidence target: coded, QA-included documents. 108 (PI, 25 Oct 2026) -- every register entry with a
# file was coded and submitted; it replaced the planned 50-75 range. 121 since 8 Nov 2026: the 108 main-study
# documents plus the 13 coded in the ZAS 2026 pilot. 136 since 26 Nov 2026: 15 more main-study documents were coded
# and included (DOC-0144..0158), so 123 main + 13 pilot. 140 since 6 Dec 2026: 4 more main-study documents (DOC-0159..0162,
# land tenure and the World Bank agriculture expenditure review), so 127 main + 13 pilot. A methodology number, so config,
# not a literal.
DOCUMENT_TARGET = env.int("DOCUMENT_TARGET", default=140)
# The ABI expert content-validation panel (apps/experts; ABI validation protocol 4.1, PI 8 Nov 2026): 12 completed
# expert questionnaires, by panel area. Once EXPERT_TARGET experts have completed, no new invitation is issued.
# Invitations go out only once EXPERT_ETHICS_REFERENCE holds the approval reference: the questionnaire and protocol
# both say they are distributed only after the required approval. 14 since 6 Dec 2026 (PI): all 14 experts who
# completed are kept in the panel. The per-area split (EXPERT_PANEL_TARGETS) still describes the original twelve.
EXPERT_TARGET = env.int("EXPERT_TARGET", default=14)
# Research assistants are paid per completion they administered or assisted (apps/ra, PI 8 Nov 2026). A respondent's
# own completion is "assisted" by the RA whose call or message came last within this many days before it.
RA_ASSIST_CREDIT_DAYS = env.int("RA_ASSIST_CREDIT_DAYS", default=14)
# What an RA earns per completion credited to them, administered or assisted, in US$ (PI, 23 Nov 2026) -- a
# questionnaire only once it has passed QA; a KII, which has no QA step, when it completes. Each credit
# keeps the amount it was recorded at (SubmissionCredit.amount_usd), so changing this pays new completions at the new
# rate without rewriting what was already earned.
RA_COMMISSION_USD = env.float("RA_COMMISSION_USD", default=2.50)
# The Research Assistant (calls) accounts whose call lists newly issued links go on (apps/ra/assignment.py, PI 12 Nov
# 2026): one username, or several separated by commas -- each link then goes to whichever has the least open work, so
# they alternate while level. Empty switches it off.
RA_NEW_LINK_ASSIGNEE = env.str("RA_NEW_LINK_ASSIGNEE", default="")
EXPERT_PANEL_TARGETS = env.dict("EXPERT_PANEL_TARGETS", cast={"value": int}, default={
    "FINANCE": 3, "AGRIBUSINESS": 3, "ECONOMICS": 2, "METHODS": 2, "FOOD_SYSTEMS": 2,
})
EXPERT_ETHICS_REFERENCE = env("EXPERT_ETHICS_REFERENCE", default="")
# The Zimbabwe Agricultural Show pilot (ZAS 2026), held as its own strand beside the main study (PI, 8 Nov 2026;
# apps/kobo/pilot.py): key:strand:asset_uid, comma-separated. Its counts are shown next to the main study's, never in
# them.
KOBO_PILOT_FORMS = env.list("KOBO_PILOT_FORMS", default=[
    "quan:QUAN:aVHdngcf5t8FMsQHh6ceSt", "kii_show:KII:a7cNGBhFWpFcSCUeKcZD6b", "kii_exec:KII:aER2JAsT72ky4LwSvbC3RQ",
    "docs:DOCUMENT:a7z85ZCaXfw4ohzuBnj723",
])

# --- AI-assisted document coding draft (apps/evidence/ai_coding.py) ---------
# PI decision, 2026-09-17: AI may draft a full answer set for the Document
# Analysis Tool from the uploaded source file, but the draft is only ever
# submitted to KoboToolbox after a Documentary RA has reviewed it -- the
# ABI dimension ratings and hypothesis-support codes this form captures ARE
# the study's documentary-analysis method, and nothing generates them as a
# completed research record without a human confirming it first
# (docs/14_DOCUMENTARY_EVIDENCE_MODULE.md). Blank key = feature not offered.
ANTHROPIC_API_KEY = env("ANTHROPIC_API_KEY", default="")
AI_DOCUMENT_CODING_MODEL = env("AI_DOCUMENT_CODING_MODEL", default="claude-opus-5")
# Optional: send document coding to another provider that speaks the Anthropic Messages API, e.g. Meta Model API
# (https://api.meta.ai, model muse-spark-1.3; the SDK adds /v1/messages). Blank = Anthropic. Only hosts on the allowlist in
# apps/evidence/ai_coding.py are accepted, and ANTHROPIC_API_KEY is never sent to another host: the other provider
# needs its own AI_DOCUMENT_CODING_API_KEY. Run `manage.py check_ai_provider` before switching.
AI_DOCUMENT_CODING_BASE_URL = env("AI_DOCUMENT_CODING_BASE_URL", default="")
AI_DOCUMENT_CODING_API_KEY = env("AI_DOCUMENT_CODING_API_KEY", default="")
# PROIT desk research is search-and-read work whose every fact a researcher accepts or rejects, so it runs on the
# cheaper model. Override with AI_PROIT_RESEARCH_MODEL (e.g. claude-opus-5) if quality needs it.
AI_PROIT_RESEARCH_MODEL = env("AI_PROIT_RESEARCH_MODEL", default="claude-sonnet-5")
# "anthropic" (default) or "meta" (Muse Spark through Meta's Responses API, apps/proit/muse.py). Meta uses only its own
# AI_PROIT_API_KEY, never ANTHROPIC_API_KEY. Switch with deploy/configure-ai-provider.sh --proit, which checks Meta
# with a synthetic public question first; turn it on only after the compare_proit_models review has passed.
AI_PROIT_PROVIDER = env("AI_PROIT_PROVIDER", default="anthropic")
# Seconds to wait before each retry when Meta answers "busy" (429/529) or a server error (5xx), or cannot be reached
# (apps/proit/muse.py post_responses). One wait per retry: three retries over about five minutes, then the search
# fails as before. Empty turns retrying off.
AI_TRANSIENT_RETRY_DELAYS = env.list("AI_TRANSIENT_RETRY_DELAYS", cast=int, default=[30, 90, 180])
# Batch email invitations (apps/invitations/batch.py). Gmail allows roughly 500 messages a day, so the daily cap
# leaves room for ordinary mail; the pause spaces messages out for the mail server.
INVITATION_EMAIL_BATCH_MAX = env.int("INVITATION_EMAIL_BATCH_MAX", default=100)
INVITATION_EMAIL_DAILY_MAX = env.int("INVITATION_EMAIL_DAILY_MAX", default=300)
INVITATION_EMAIL_PAUSE_SECONDS = env.float("INVITATION_EMAIL_PAUSE_SECONDS", default=1.0)
# Contact finder (apps/contacts/contact_finder.py): most cases one batch may queue. It runs on PROIT's provider and key.
CONTACT_FINDER_BATCH_MAX = env.int("CONTACT_FINDER_BATCH_MAX", default=25)
AI_PROIT_API_KEY = env("AI_PROIT_API_KEY", default="")

# --- KoboToolbox submission (apps/evidence/kobo_submit.py) ------------------
# The OpenRosa endpoint every ODK-compatible client (KoboCollect, Enketo)
# submits completed forms to: POST {base}/{KOBO_ACCOUNT_USERNAME}/submission.
# A different host from KOBO_API_BASE_URL (kf.) -- confirmed 2026-09-17
# against the live project's own deployment__data_download_links, which are
# all served from kc., not kf.
KOBO_OPENROSA_BASE_URL = env("KOBO_OPENROSA_BASE_URL", default="https://kc.kobotoolbox.org")
KOBO_ACCOUNT_USERNAME = env("KOBO_ACCOUNT_USERNAME", default="")

# --- Email (PDF copies of completed forms) ---------------------------------
# Blank EMAIL_HOST means "not set up": the portal says so instead of trying.
EMAIL_BACKEND = env("EMAIL_BACKEND", default="django.core.mail.backends.smtp.EmailBackend")
EMAIL_HOST = env("EMAIL_HOST", default="")
EMAIL_PORT = env.int("EMAIL_PORT", default=587)
EMAIL_HOST_USER = env("EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", default="")
EMAIL_USE_TLS = env.bool("EMAIL_USE_TLS", default=True)
EMAIL_USE_SSL = env.bool("EMAIL_USE_SSL", default=False)
EMAIL_TIMEOUT = env.int("EMAIL_TIMEOUT", default=30)
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", default="ABF-FST Research <noreply@research.agribizframework.com>")
STUDY_REPLY_TO_EMAIL = env("STUDY_REPLY_TO_EMAIL", default="")

# --- Reading replies from the study mailbox (apps/messaging/mailbox.py, 2026-10-12) -----------------
# Blank EMAIL_IMAP_HOST = off. Uses EMAIL_HOST_USER / EMAIL_HOST_PASSWORD (for Gmail, the same app password as sending).
# Only emails from or to an address on a case or KII record are copied in; nothing in the mailbox is changed.
EMAIL_IMAP_HOST = env("EMAIL_IMAP_HOST", default="")
EMAIL_IMAP_PORT = env.int("EMAIL_IMAP_PORT", default=993)
EMAIL_INBOX_FOLDER = env("EMAIL_INBOX_FOLDER", default="INBOX")
# The account's sent folder, for emails the team wrote in Gmail itself. Blank = not read.
EMAIL_SENT_FOLDER = env("EMAIL_SENT_FOLDER", default="[Gmail]/Sent Mail")
EMAIL_INBOX_POLL_MINUTES = env.int("EMAIL_INBOX_POLL_MINUTES", default=3)
# How far back the first read of a folder looks.
EMAIL_INBOX_BACKFILL_DAYS = env.int("EMAIL_INBOX_BACKFILL_DAYS", default=30)
EMAIL_INBOX_MAX_PER_RUN = env.int("EMAIL_INBOX_MAX_PER_RUN", default=300)

# --- Messages written by the team in Communications (apps/messaging/communications.py, 2026-10-12) -----
# AGENTS.md rule 2: words a respondent must never see from this study. A message containing one (as a word or the start
# of one, so "guarantee" also catches "guaranteed") is refused.
COMMUNICATION_BLOCKED_PHRASES = env.list("COMMUNICATION_BLOCKED_PHRASES", default=[
    "approved", "loan approval", "credit rating", "bankability score", "guarantee",
])
COMMUNICATION_MAX_LENGTH = env.int("COMMUNICATION_MAX_LENGTH", default=3000)
# A written WhatsApp or SMS message longer than this goes out as numbered parts, "(1/2) ...": Twilio refuses a body over
# 1,600 characters (2026-10-17: a 2,600-character study background was refused). Below 1,600 to leave room for "(1/2) ".
COMMUNICATION_TEXT_PART_MAX = env.int("COMMUNICATION_TEXT_PART_MAX", default=1500)
# Meta's limit on a WhatsApp template's body once its variables are filled in. Over it, Twilio fails the message with
# 63021 "Channel invalid content error" (2026-10-21: the thank-you and the introductions for long organisation names).
WHATSAPP_TEMPLATE_BODY_MAX = env.int("WHATSAPP_TEMPLATE_BODY_MAX", default=1024)

# --- SMS and WhatsApp through Twilio (apps/messaging/twilio_client.py, 2026-10-07) -----
# Set with deploy/configure-twilio.sh. Each channel is offered only once its own values are set, so SMS can go live
# while the WhatsApp sender and templates are still waiting for Meta. These replace the never-provisioned Meta Cloud
# API settings (WHATSAPP_API_BASE_URL/TOKEN) the first reminder code was written against.
TWILIO_ACCOUNT_SID = env("TWILIO_ACCOUNT_SID", default="")
TWILIO_AUTH_TOKEN = env("TWILIO_AUTH_TOKEN", default="")
# A registered sender name (e.g. CUT-ABFFST) or an international number in +E.164 form.
TWILIO_SMS_FROM = env("TWILIO_SMS_FROM", default="")
# The WhatsApp sender registered on Twilio, +E.164 (sent as whatsapp:+...).
TWILIO_WHATSAPP_FROM = env("TWILIO_WHATSAPP_FROM", default="")
# Meta-approved templates in Twilio's Content Template Builder (HX... ids). Invitation variables, in order:
# {{1}} who it is for, {{2}} the personal link, {{3}} valid-until date, {{4}} the manual code. Reminders: none.
TWILIO_WA_CONTENT_INVITATION = env("TWILIO_WA_CONTENT_INVITATION", default="")
TWILIO_WA_CONTENT_KII_INVITATION = env("TWILIO_WA_CONTENT_KII_INVITATION", default="")
TWILIO_WA_CONTENT_REMINDER_DAY2 = env("TWILIO_WA_CONTENT_REMINDER_DAY2", default="")
TWILIO_WA_CONTENT_REMINDER_DAY7 = env("TWILIO_WA_CONTENT_REMINDER_DAY7", default="")
# Most messages each channel may send in a day (invitations and automatic reminders together).
TWILIO_SMS_DAILY_MAX = env.int("TWILIO_SMS_DAILY_MAX", default=150)
# The study's own ceiling on different people sent a WhatsApp template in 24 hours (PI decision, 2026-10-14: 500).
# Meta's own limit for the number applies on top and is read from Twilio (twilio_client.meta_messaging_limit).
TWILIO_WHATSAPP_DAILY_MAX = env.int("TWILIO_WHATSAPP_DAILY_MAX", default=500)
# The Cost screen warns when the Twilio balance falls below this many US dollars, or below this many days at the last
# 7 days' rate of spending (22 Nov 2026, twilio_client.account_balance). When it runs out WhatsApp stops.
TWILIO_BALANCE_WARN_USD = env.float("TWILIO_BALANCE_WARN_USD", default=5.0)
TWILIO_BALANCE_WARN_DAYS = env.int("TWILIO_BALANCE_WARN_DAYS", default=7)
# A WhatsApp/SMS still showing Queued or Sent this many minutes after sending is checked with Twilio directly, back to
# this many hours (25 Nov 2026, outbound.recheck_statuses): a lost delivery report no longer leaves it Sent for good.
TWILIO_STATUS_RECHECK_AFTER_MINUTES = env.int("TWILIO_STATUS_RECHECK_AFTER_MINUTES", default=15)

# The fieldwork data-lock date (AGENTS.md rule 7: a methodology date is config, not a literal). It was hardcoded as
# 30 Nov 2026 in two places; on 1 Dec 2026 the PI extended it to 15 Jan 2027 on the supervisor's advice (to use the
# holiday; the new semester starts in January, so this is the last extension). Change it in backend/.env.
DATA_LOCK_DATE = date.fromisoformat(env.str("DATA_LOCK_DATE", default="2027-01-15"))
# KII interviews that must pass QA before KII recruitment closes by itself (PI, 2 Dec 2026; apps/kii/closure.py).
# Recruitment closed at 60 on 2 Dec 2026. 70 since 6 Dec 2026 (PI): the 3 interviews that arrived after closing passed
# QA and count, so 63 main + 7 ZAS 2026 pilot = 70, the dashboard's convention of target = main + pilot (as for
# DOCUMENT_TARGET). Raising it does not reopen recruitment: the closure is recorded once.
# 60 again since 7 Dec 2026 (PI): 15 template-like interviews were excluded (QA Rejected), leaving 48 main + 7 pilot.
# Changing it never reopens or re-closes recruitment.
KII_TARGET = env.int("KII_TARGET", default=60)
# Weekly and daily fieldwork targets (PI, 4 Dec 2026): questionnaires completed (organisations passed QA) per week
# for the team, and per research assistant per day. Config, not literals (AGENTS.md rule 7).
QUAN_WEEKLY_TARGET = env.int("QUAN_WEEKLY_TARGET", default=50)
RA_DAILY_TARGET = env.int("RA_DAILY_TARGET", default=10)
TWILIO_STATUS_RECHECK_WITHIN_HOURS = env.int("TWILIO_STATUS_RECHECK_WITHIN_HOURS", default=72)
# Twilio's price per SMS segment to Zimbabwe (checked 2026-10-07), for the cost estimate shown before a batch.
TWILIO_SMS_SEGMENT_PRICE_USD = env.float("TWILIO_SMS_SEGMENT_PRICE_USD", default=0.3212)
# Appended to every SMS when set. Two-way SMS is not available in Zimbabwe, so a respondent cannot reply STOP; the
# wording is the PI's to approve (consent and ethics wording), e.g. "To stop messages, call 0773943709."
TWILIO_SMS_OPT_OUT_LINE = env("TWILIO_SMS_OPT_OUT_LINE", default="")
# "Ask first" introductions (apps/messaging/outreach.py, 2026-10-07): a WhatsApp template asking the organisation to take
# part, with Yes / No quick-reply buttons ({{1}} the organisation), and its reminder. Replies arrive on the WhatsApp
# sender's incoming-message webhook, https://<APP_DOMAIN>/api/v1/twilio/inbound/.
TWILIO_WA_CONTENT_INTRO = env("TWILIO_WA_CONTENT_INTRO", default="")
TWILIO_WA_CONTENT_INTRO_REMINDER = env("TWILIO_WA_CONTENT_INTRO_REMINDER", default="")
# "Ask first" for KII informants (2026-10-14): their own introduction and reminder, addressed to a named person.
TWILIO_WA_CONTENT_KII_INTRO = env("TWILIO_WA_CONTENT_KII_INTRO", default="")
TWILIO_WA_CONTENT_KII_INTRO_REMINDER = env("TWILIO_WA_CONTENT_KII_INTRO_REMINDER", default="")
# A replacement wording for each introduction (PI, 18 Oct 2026), submitted to Meta: sent instead of the current one only
# once Meta has approved it (outreach._intro_content), so nothing waits on a person to switch it over.
TWILIO_WA_CONTENT_INTRO_NEXT = env("TWILIO_WA_CONTENT_INTRO_NEXT", default="")
TWILIO_WA_CONTENT_KII_INTRO_NEXT = env("TWILIO_WA_CONTENT_KII_INTRO_NEXT", default="")
# The same new wording with the study's clearance letters as a PDF above it (2026-10-19), preferred over *_NEXT once
# Meta approves it.
TWILIO_WA_CONTENT_INTRO_LETTERS = env("TWILIO_WA_CONTENT_INTRO_LETTERS", default="")
TWILIO_WA_CONTENT_KII_INTRO_LETTERS = env("TWILIO_WA_CONTENT_KII_INTRO_LETTERS", default="")
# Thanking a participant who completed (PI, 18 Oct 2026): {{1}} who, {{2}} "questionnaire" or "key informant interview",
# with buttons for the findings summary, a workshop invitation or both. Sent only once Meta has approved it; until
# then the thank-you goes by email where there is an address (apps/messaging/thanks.py).
TWILIO_WA_CONTENT_THANK_YOU = env("TWILIO_WA_CONTENT_THANK_YOU", default="")
# The study information documents as a PDF above a short message (19 Nov 2026, apps/clearance/brief.py): how the
# study number sends them to someone outside WhatsApp's 24-hour window. {{1}} who; the PDF is the fixed
# ABF-FST-Study-Information.pdf address. Used only once Meta has approved it.
TWILIO_WA_CONTENT_STUDY_INFO = env("TWILIO_WA_CONTENT_STUDY_INFO", default="")
# The study's clearance letters as one PDF at https://<APP_DOMAIN>/api/v1/study-letters/<key>/ABF-FST-Study-Letters.pdf,
# for WhatsApp to show above the introduction (2026-10-19). Blank = not served. Any long random string.
STUDY_LETTERS_KEY = env("STUDY_LETTERS_KEY", default="")
# Days with no reply before the one reminder, then days after it before the case is listed for RAs to phone.
# Voice notes, pictures and files people send on WhatsApp are copied into PRIVATE_DATA_ROOT (apps/messaging/media.py).
WHATSAPP_MEDIA_MAX_MB = env.float("WHATSAPP_MEDIA_MAX_MB", default=16)
# Sending documents, pictures, videos and voice notes from Communications (apps/messaging/media_out.py, 2026-11-04).
# WhatsApp takes pictures up to 5 MB and other media up to 16 MB; Twilio fetches each file through a signed link that
# stops working after WHATSAPP_MEDIA_LINK_MINUTES.
WHATSAPP_IMAGE_MAX_MB = env.float("WHATSAPP_IMAGE_MAX_MB", default=5)
WHATSAPP_MEDIA_LINK_MINUTES = env.int("WHATSAPP_MEDIA_LINK_MINUTES", default=60)
WHATSAPP_MEDIA_FILES_PER_SEND = env.int("WHATSAPP_MEDIA_FILES_PER_SEND", default=10)
# A WhatsApp message that is not a clear YES or NO waits for a person on Communications with no automatic answer
# (PI decision, 2026-10-14). True brings back the one-a-day automatic answer (apps/messaging/outreach.py).
OUTREACH_AUTO_ANSWER_OTHER = env.bool("OUTREACH_AUTO_ANSWER_OTHER", default=False)
OUTREACH_REMINDER_DAYS = env.int("OUTREACH_REMINDER_DAYS", default=3)
OUTREACH_GIVE_UP_DAYS = env.int("OUTREACH_GIVE_UP_DAYS", default=4)
# A reply counts as YES or NO when the whole message (or the quick-reply button) is one of these words, so
# "no problem" or "yes, but who is this?" go to an RA instead. English, Shona and Ndebele.
OUTREACH_YES_WORDS = env.list("OUTREACH_YES_WORDS", default=["YES", "Y", "HONGU", "EHE", "YEBO", "OK", "OKAY"])
OUTREACH_NO_WORDS = env.list("OUTREACH_NO_WORDS", default=["NO", "N", "STOP", "HAPANA", "AIWA", "AIHWA", "CHA", "HATSHI",
                                                            "UNSUBSCRIBE"])
# A short reply also counts when it holds yes-words only (or no-words only) and every other word is one of these
# greetings or courtesies -- "Good day YES", "Yes please, send it", "No thank you" (2026-10-19: KII-0181 answered
# "Good day YES" and waited for a person). A question, a mix of yes and no, or any other word still goes to a person.
OUTREACH_REPLY_COURTESY_WORDS = env.list("OUTREACH_REPLY_COURTESY_WORDS", default=[
    "GOOD", "DAY", "MORNING", "AFTERNOON", "EVENING", "HI", "HIE", "HELLO", "DEAR", "SIR", "MADAM", "MAAM", "PLEASE", "PLS",
    "THANK", "THANKS", "THANKYOU", "YOU", "SEND", "IT", "GO", "AHEAD", "MHORO", "MANGWANANI", "MASIKATI", "MANHERU",
    "SAWUBONA", "NDATENDA", "SIYABONGA"])
# A business WhatsApp's automatic greeting sent back to an introduction ("Thank you for contacting X! Please let us know
# how we can help you.", "We're unavailable right now") is shown in the conversation but does not wait for a person,
# and the introduction stays open so its reminder still goes (PI request, 2026-10-20: 28 of 41 waiting messages were
# these). A message counts when one of these patterns (regular expressions, matched case-insensitively) is found in it
# and it holds no yes- or no-word, no phone number, no shared contact and no question other than one matching
# OUTREACH_AUTO_REPLY_QUESTION_PATTERNS ("How can we help you?"). Patterns are separated by commas, so none may hold one.
OUTREACH_AUTO_REPLY_PATTERNS = env.list("OUTREACH_AUTO_REPLY_PATTERNS", default=[
    r"thank you for (contacting|your message|reaching out)", r"welcome to", r"unavailable right now",
    r"currently unavailable", r"will (get back|respond|be attending)", r"whatsapp channel", r"let us know how we can"])
OUTREACH_AUTO_REPLY_QUESTION_PATTERNS = env.list("OUTREACH_AUTO_REPLY_QUESTION_PATTERNS", default=[
    r"how (can|may|could) (we|i) (help|assist|serve)"])

# --- Celery (reconciliation + reminder queue only -- docs/04_TECH_STACK.md) -
CELERY_BROKER_URL = env("CELERY_BROKER_URL", default="redis://localhost:6379/0")
CELERY_RESULT_BACKEND = CELERY_BROKER_URL
# Keep retrying the Redis connection while a worker starts (the current behaviour, made explicit: Celery 6 stops
# doing it by default, and every worker start warned about it).
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True
CELERY_TASK_ALWAYS_EAGER = env.bool("CELERY_TASK_ALWAYS_EAGER", default=False)
CELERY_TASK_SERIALIZER = "json"
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TIMEZONE = TIME_ZONE
CELERY_BEAT_SCHEDULER = "django_celery_beat.schedulers:DatabaseScheduler"
# Contact searches have their own lane (systemd/drp-celery-research.service): a batch takes most of an hour and must
# not hold up the KoboToolbox sync, AI drafts or email batches on the default worker (-Q celery).
CELERY_TASK_ROUTES = {"apps.contacts.tasks.search_contacts": {"queue": "research"}}

# --- Backups (docs/23_DEPLOYMENT_ARCHITECTURE.md RPO/RTO targets) ----------
BACKUP_RPO_HOURS = env.int("BACKUP_RPO_HOURS", default=4)
BACKUP_RTO_HOURS = env.int("BACKUP_RTO_HOURS", default=4)
