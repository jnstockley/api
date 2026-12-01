import hmac
import os

from fastapi import APIRouter, HTTPException, Request, Security
from nctalk import TalkMessenger
from pydantic import BaseModel, Field, HttpUrl, ValidationError
from starlette.concurrency import run_in_threadpool

from util.auth import get_token_header
from util.logging import logger
from util.mail import EmailSender, SMTPConfig, TemplateRenderer

router = APIRouter(prefix="/webhook")

CODE_SCANNING_ACTIONS = {
    "created": "created",
    "closed_by_user": "dismissed",
    "fixed": "fixed",
    "reopened": "reopened",
    "reopened_by_user": "reopened",
    "updated_assignment": "assignment updated",
}
TRIVY_NOTIFICATION_FIELDS = (
    "Package",
    "Severity",
    "Installed Version",
    "Fixed Version",
)


class NextcloudTalkWebhook(BaseModel):
    header: str = Field(..., min_length=1, max_length=200)
    message: str = Field(..., min_length=1, max_length=32000)


class BeszelWebhook(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    message: str = Field(..., min_length=1, max_length=32000)


class GitHubCodeScanningTool(BaseModel):
    name: str


class GitHubCodeScanningMessage(BaseModel):
    text: str | None = None


class GitHubCodeScanningInstance(BaseModel):
    ref: str | None = None
    message: GitHubCodeScanningMessage | None = None


class GitHubCodeScanningAlert(BaseModel):
    number: int = Field(gt=0)
    html_url: HttpUrl
    tool: GitHubCodeScanningTool | None = None
    most_recent_instance: GitHubCodeScanningInstance | None = None
    instances: list[GitHubCodeScanningInstance] = Field(default_factory=list)


class GitHubRepository(BaseModel):
    full_name: str = Field(min_length=1)


class GitHubCodeScanningWebhook(BaseModel):
    alert: GitHubCodeScanningAlert
    repository: GitHubRepository
    ref: str | None = None


class PveUpsWebhook(BaseModel):
    subject: str = Field(..., min_length=1, max_length=200)
    body: str = Field(..., min_length=1, max_length=32000)
    severity: str = Field(..., min_length=1, max_length=32000)
    severity_upper: str = Field(..., min_length=1, max_length=32000)
    facts: str = Field(..., min_length=1, max_length=32000)
    timestamp: str = Field(..., min_length=1, max_length=32000)
    version: str = Field(..., min_length=1, max_length=32000)
    to: str = Field(..., min_length=1, max_length=32000)


def send_nextcloud_talk(message: str, config_prefix: str) -> None:
    endpoint_url = os.environ.get("NEXTCLOUD_URL", "").strip()
    token = os.environ.get(f"{config_prefix}_TOKEN", "").strip()
    secret = os.environ.get(f"{config_prefix}_SECRET", "").strip()

    if not endpoint_url or not token or not secret:
        raise HTTPException(status_code=500, detail="Nextcloud Talk is not configured")
    if not endpoint_url.startswith("https://"):
        raise HTTPException(status_code=500, detail="NEXTCLOUD_URL must use https://")

    messenger = TalkMessenger(endpoint_url=endpoint_url, token=token, secret=secret)

    if not messenger.send(message):
        logger.error("Failed to send message to Nextcloud Talk (%s)", config_prefix)
        raise HTTPException(
            status_code=502, detail="Failed to send message to Nextcloud Talk"
        )


def trivy_notification_details(
    alert: GitHubCodeScanningAlert, ref: str | None
) -> list[str]:
    if alert.tool is None or alert.tool.name.casefold() != "trivy":
        return []

    instances = list(alert.instances)
    if alert.most_recent_instance is not None:
        instances.insert(0, alert.most_recent_instance)
    if ref:
        instances.sort(key=lambda instance: instance.ref != ref)

    for instance in instances:
        if instance.message is None or not instance.message.text:
            continue

        fields = {}
        for line in instance.message.text.splitlines():
            label, _, value = line.partition(":")
            if label in ("Match", "Message", "Link"):
                break
            if label in TRIVY_NOTIFICATION_FIELDS and value.strip():
                fields[label] = value.strip()

        if fields:
            return [
                f"{label}: {fields[label]}"
                for label in TRIVY_NOTIFICATION_FIELDS
                if label in fields
            ]

    return []


@router.post("/databasus", dependencies=[Security(get_token_header)])
async def databasus(webhook: NextcloudTalkWebhook):
    if webhook.header.strip() == "":
        raise HTTPException(status_code=422, detail="header cannot be empty")
    if webhook.message.strip() == "":
        raise HTTPException(status_code=422, detail="message cannot be empty")

    send_nextcloud_talk(f"**{webhook.header}**\n{webhook.message}", "NEXTCLOUD_TALK")
    return {"status": "sent"}


@router.post("/beszel", dependencies=[Security(get_token_header)])
async def beszel(webhook: BeszelWebhook):
    if webhook.title.strip() == "":
        raise HTTPException(status_code=422, detail="title cannot be empty")
    if webhook.message.strip() == "":
        raise HTTPException(status_code=422, detail="message cannot be empty")

    send_nextcloud_talk(
        f"**{webhook.title}**\n{webhook.message}", "BESZEL_NEXTCLOUD_TALK"
    )
    return {"status": "sent"}


@router.post("/github/code-scanning")
async def github_code_scanning_alert(request: Request):
    secret = os.environ.get("GITHUB_WEBHOOK_SECRET", "")
    if not secret.strip():
        raise HTTPException(status_code=500, detail="GitHub webhook is not configured")

    body = await request.body()
    digest = hmac.digest(secret.encode(), body, "sha256").hex()
    signature = request.headers.get("X-Hub-Signature-256", "")
    if not hmac.compare_digest(signature.encode(), f"sha256={digest}".encode()):
        raise HTTPException(status_code=401, detail="Invalid GitHub webhook signature")

    if request.headers.get("X-GitHub-Event") != "code_scanning_alert":
        return {"status": "ignored"}

    try:
        payload = await request.json()
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="Invalid GitHub webhook JSON"
        ) from exc

    action = payload.get("action") if isinstance(payload, dict) else None
    if not isinstance(action, str) or not action:
        raise HTTPException(status_code=422, detail="Missing or invalid GitHub action")
    if action not in CODE_SCANNING_ACTIONS:
        return {"status": "ignored"}

    try:
        webhook = GitHubCodeScanningWebhook.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(
            status_code=422, detail="Invalid GitHub code scanning alert payload"
        ) from exc

    description = CODE_SCANNING_ACTIONS[action]
    message = "\n".join(
        [
            f"**GitHub code scanning alert {description}**",
            f"{webhook.repository.full_name} #{webhook.alert.number}",
            *trivy_notification_details(webhook.alert, webhook.ref),
            str(webhook.alert.html_url),
        ]
    )
    await run_in_threadpool(send_nextcloud_talk, message, "GITHUB_NEXTCLOUD_TALK")
    return {"status": "sent"}


@router.post("/pve-ups", dependencies=[Security(get_token_header)])
async def pve_ups(webhook: PveUpsWebhook):
    if not os.environ.get("SMTP_HOST") or not os.environ.get("SMTP_PORT"):
        raise HTTPException(status_code=500, detail="SMTP is not configured")
    if not os.environ.get("SMTP_USERNAME") or not os.environ.get("SMTP_PASSWORD"):
        raise HTTPException(
            status_code=500, detail="SMTP credentials are not configured"
        )

    if webhook.body.strip() == "":
        raise HTTPException(status_code=422, detail="body cannot be empty")
    if webhook.facts.strip() == "":
        raise HTTPException(status_code=422, detail="facts cannot be empty")
    if webhook.timestamp.strip() == "":
        raise HTTPException(status_code=422, detail="timestamp cannot be empty")
    if webhook.subject.strip() == "":
        raise HTTPException(status_code=422, detail="subject cannot be empty")
    if webhook.to.strip() == "":
        raise HTTPException(status_code=422, detail="to cannot be empty")
    if webhook.severity.strip() == "":
        raise HTTPException(status_code=422, detail="severity cannot be empty")
    if webhook.version.strip() == "":
        raise HTTPException(status_code=422, detail="version cannot be empty")
    if webhook.severity_upper.strip() == "":
        raise HTTPException(status_code=422, detail="severity_upper cannot be empty")

    host = os.environ.get("SMTP_HOST")
    port = int(os.environ.get("SMTP_PORT", "0"))
    username = os.environ.get("SMTP_USERNAME")
    password = os.environ.get("SMTP_PASSWORD")

    smtp_config = SMTPConfig(host=host, port=port, username=username, password=password)

    with EmailSender(smtp_config) as sender:
        renderer = TemplateRenderer(templates_dir="templates")
        sender.send_templated(
            renderer=renderer,
            sender_addr="PVE UPS <no-reply@jstockley.com>",
            template="pve_ups_email.html",
            subject=webhook.subject,
            to=[webhook.to],
            context={
                "body": webhook.body,
                "subject": webhook.subject,
                "facts": parse_facts(webhook.facts),
                "timestamp": webhook.timestamp,
                "severity": webhook.severity,
                "severity_upper": webhook.severity.upper(),
                "version": webhook.version,
            },
        )

    return {"status": "sent"}


def parse_facts(facts_text: str) -> list[dict]:
    """Turn PVE-UPS's rendered 'facts' string into {label, value} rows."""
    facts = []
    for line in facts_text.splitlines():
        line = line.strip()
        if not line:
            continue
        if ":" in line:
            label, _, value = line.partition(":")
            facts.append({"label": label.strip(), "value": value.strip()})
        else:
            facts.append(
                {"label": "", "value": line}
            )  # no colon: show it anyway, don't drop it
    return facts
