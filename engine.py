"""
Python Workflow Engine
Reads workflow definitions from YAML and executes steps sequentially.
Supported step types: http_request, transform, notify (email/webhook).
"""

import json
import logging
import os
import smtplib
import time
from dataclasses import dataclass, field
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any, Optional

import httpx
import yaml
from dotenv import load_dotenv
from jinja2 import Template

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass
class StepResult:
    step_name: str
    success: bool
    output: Any = None
    error: str = ""
    duration_ms: float = 0.0


@dataclass
class WorkflowResult:
    workflow_name: str
    success: bool
    steps: list[StepResult] = field(default_factory=list)

    def summary(self) -> str:
        total = len(self.steps)
        passed = sum(1 for s in self.steps if s.success)
        return f"{self.workflow_name}: {passed}/{total} steps succeeded."


# ---------------------------------------------------------------------------
# Context — shared data bag passed between steps
# ---------------------------------------------------------------------------

class Context(dict):
    """Mutable dict shared across all steps in a workflow run."""

    def render(self, template_str: str) -> str:
        """Render a Jinja2 template string using current context values."""
        return Template(template_str).render(**self)


# ---------------------------------------------------------------------------
# Step executors
# ---------------------------------------------------------------------------

def run_http_request(config: dict, ctx: Context) -> Any:
    """Execute an HTTP request and return parsed JSON (or raw text)."""
    method: str = config.get("method", "GET").upper()
    url: str = ctx.render(config["url"])
    headers: dict = {k: ctx.render(str(v)) for k, v in config.get("headers", {}).items()}
    body: Optional[dict] = config.get("body")
    timeout: float = float(config.get("timeout", 15))

    if body:
        body = json.loads(ctx.render(json.dumps(body)))

    logger.info("HTTP %s %s", method, url)
    response = httpx.request(method, url, headers=headers, json=body, timeout=timeout)
    response.raise_for_status()

    try:
        return response.json()
    except Exception:
        return response.text


def run_transform(config: dict, ctx: Context) -> Any:
    """
    Transform context data using a simple mapping or expression.
    Supports: extract (key path), template (Jinja2 string), or python_expr.
    """
    mode: str = config.get("mode", "extract")

    if mode == "extract":
        source = ctx
        for key in config["path"].split("."):
            source = source[key] if isinstance(source, dict) else getattr(source, key)
        return source

    if mode == "template":
        return ctx.render(config["template"])

    if mode == "python_expr":
        # Restricted eval — only safe builtins + context
        safe_globals = {"__builtins__": {}, "len": len, "str": str, "int": int, "float": float}
        return eval(config["expression"], safe_globals, dict(ctx))  # noqa: S307

    raise ValueError(f"Unknown transform mode: {mode}")


def run_notify(config: dict, ctx: Context) -> str:
    """Send a notification via email or outbound webhook."""
    channel: str = config.get("channel", "webhook")

    if channel == "email":
        return _send_email(config, ctx)
    if channel == "webhook":
        return _send_webhook(config, ctx)

    raise ValueError(f"Unknown notify channel: {channel}")


def _send_email(config: dict, ctx: Context) -> str:
    smtp_host = os.environ["SMTP_HOST"]
    smtp_port = int(os.getenv("SMTP_PORT", "587"))
    smtp_user = os.environ["SMTP_USER"]
    smtp_pass = os.environ["SMTP_PASS"]

    msg = MIMEText(ctx.render(config["body"]))
    msg["Subject"] = ctx.render(config.get("subject", "Workflow Notification"))
    msg["From"] = smtp_user
    msg["To"] = ctx.render(config["to"])

    with smtplib.SMTP(smtp_host, smtp_port) as server:
        server.starttls()
        server.login(smtp_user, smtp_pass)
        server.send_message(msg)

    logger.info("Email sent to %s", msg["To"])
    return f"Email delivered to {msg['To']}"


def _send_webhook(config: dict, ctx: Context) -> str:
    url = ctx.render(config["url"])
    payload = json.loads(ctx.render(json.dumps(config.get("payload", {}))))
    resp = httpx.post(url, json=payload, timeout=10)
    resp.raise_for_status()
    logger.info("Outbound webhook sent to %s — status %d", url, resp.status_code)
    return f"Webhook delivered: {resp.status_code}"


# ---------------------------------------------------------------------------
# Step dispatcher
# ---------------------------------------------------------------------------

STEP_HANDLERS = {
    "http_request": run_http_request,
    "transform": run_transform,
    "notify": run_notify,
}


def execute_step(step: dict, ctx: Context) -> StepResult:
    """Dispatch and execute a single workflow step."""
    name: str = step.get("name", "unnamed_step")
    step_type: str = step["type"]
    output_key: Optional[str] = step.get("output_key")
    on_failure: str = step.get("on_failure", "abort")  # abort | continue

    handler = STEP_HANDLERS.get(step_type)
    if not handler:
        return StepResult(name, success=False, error=f"Unknown step type: {step_type}")

    t0 = time.perf_counter()
    try:
        result = handler(step.get("config", {}), ctx)
        duration = (time.perf_counter() - t0) * 1000
        if output_key:
            ctx[output_key] = result
            logger.info("Step '%s' → ctx['%s'] = %s", name, output_key, str(result)[:80])
        return StepResult(name, success=True, output=result, duration_ms=round(duration, 2))
    except Exception as exc:
        duration = (time.perf_counter() - t0) * 1000
        logger.error("Step '%s' failed: %s", name, exc)
        return StepResult(name, success=False, error=str(exc), duration_ms=round(duration, 2))


# ---------------------------------------------------------------------------
# Workflow runner
# ---------------------------------------------------------------------------

class WorkflowEngine:
    """Load and run YAML-defined workflows."""

    def __init__(self, workflows_dir: str = "workflows") -> None:
        self.workflows_dir = Path(workflows_dir)

    def load(self, name: str) -> dict:
        """Load a workflow YAML by name (with or without .yaml extension)."""
        path = self.workflows_dir / (name if name.endswith(".yaml") else f"{name}.yaml")
        if not path.exists():
            raise FileNotFoundError(f"Workflow not found: {path}")
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f)

    def run(self, workflow_name: str, initial_context: Optional[dict] = None) -> WorkflowResult:
        """Execute a workflow by name and return the aggregated result."""
        definition = self.load(workflow_name)
        wf_name: str = definition.get("name", workflow_name)
        steps: list[dict] = definition.get("steps", [])

        ctx = Context(initial_context or {})
        ctx.update(definition.get("variables", {}))

        logger.info("Starting workflow: %s (%d steps)", wf_name, len(steps))
        results: list[StepResult] = []

        for step in steps:
            step_result = execute_step(step, ctx)
            results.append(step_result)

            if not step_result.success and step.get("on_failure", "abort") == "abort":
                logger.error("Aborting workflow '%s' at step '%s'.", wf_name, step_result.step_name)
                break

        overall = all(r.success for r in results)
        wf_result = WorkflowResult(workflow_name=wf_name, success=overall, steps=results)
        logger.info(wf_result.summary())
        return wf_result


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Python Workflow Engine")
    parser.add_argument("workflow", help="Workflow name or path (e.g. fetch_and_notify)")
    parser.add_argument("--workflows-dir", default="workflows", help="Directory containing workflow YAML files")
    parser.add_argument("--var", nargs="*", metavar="KEY=VALUE", help="Override context variables")
    args = parser.parse_args()

    initial: dict[str, str] = {}
    for kv in (args.var or []):
        if "=" in kv:
            k, v = kv.split("=", 1)
            initial[k] = v

    engine = WorkflowEngine(workflows_dir=args.workflows_dir)
    result = engine.run(args.workflow, initial_context=initial)

    print(f"\n{'SUCCESS' if result.success else 'FAILED'}: {result.summary()}")
    for step in result.steps:
        icon = "✓" if step.success else "✗"
        print(f"  {icon} {step.step_name} ({step.duration_ms:.0f}ms)")
        if not step.success:
            print(f"    Error: {step.error}")

    raise SystemExit(0 if result.success else 1)


if __name__ == "__main__":
    main()
