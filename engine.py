"""
Python Workflow Engine
Reads workflow definitions from YAML and executes steps sequentially.
Supported step types: http_request, transform, notify (email/webhook).
"""

import ast
import logging
import operator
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
from jinja2.sandbox import SandboxedEnvironment

load_dotenv(Path(__file__).resolve().parent / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

_jinja = SandboxedEnvironment(autoescape=False)


class WorkflowError(Exception):
    """Raised when a workflow definition is invalid."""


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
    attempts: int = 1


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
        """Render a Jinja2 template string (sandboxed) using current context values."""
        return _jinja.from_string(template_str).render(**self)

    def render_value(self, value: Any) -> Any:
        """Recursively render every string inside dicts/lists, keeping other types intact."""
        if isinstance(value, str):
            return self.render(value)
        if isinstance(value, dict):
            return {k: self.render_value(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.render_value(v) for v in value]
        return value


# ---------------------------------------------------------------------------
# Safe expression evaluator (replaces eval)
# ---------------------------------------------------------------------------

_BIN_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS = {ast.USub: operator.neg, ast.UAdd: operator.pos, ast.Not: operator.not_}
_CMP_OPS = {
    ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt, ast.LtE: operator.le,
    ast.Gt: operator.gt, ast.GtE: operator.ge, ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
}
_SAFE_FUNCS = {
    "len": len, "str": str, "int": int, "float": float, "bool": bool,
    "round": round, "abs": abs, "min": min, "max": max, "sum": sum,
    "sorted": sorted, "lower": lambda s: str(s).lower(), "upper": lambda s: str(s).upper(),
}
_MAX_POW = 1000


def safe_eval(expression: str, names: dict) -> Any:
    """
    Evaluate a small expression language: literals, arithmetic, comparisons,
    boolean logic, conditional expressions, subscripts, list/dict literals and
    a whitelist of functions. No attribute access, no imports, no dunders.
    """
    tree = ast.parse(expression, mode="eval")

    def ev(node: ast.AST) -> Any:
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            if node.id in ("True", "False", "None"):
                return {"True": True, "False": False, "None": None}[node.id]
            if node.id in names:
                return names[node.id]
            raise NameError(f"Unknown name in expression: {node.id}")
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
            left, right = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Pow) and isinstance(right, (int, float)) and abs(right) > _MAX_POW:
                raise ValueError("Exponent too large")
            return _BIN_OPS[type(node.op)](left, right)
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
            return _UNARY_OPS[type(node.op)](ev(node.operand))
        if isinstance(node, ast.BoolOp):
            values = [ev(v) for v in node.values]
            return all(values) if isinstance(node.op, ast.And) else any(values)
        if isinstance(node, ast.Compare):
            left = ev(node.left)
            for op, comp in zip(node.ops, node.comparators):
                if type(op) not in _CMP_OPS:
                    raise ValueError(f"Operator not allowed: {type(op).__name__}")
                right = ev(comp)
                if not _CMP_OPS[type(op)](left, right):
                    return False
                left = right
            return True
        if isinstance(node, ast.IfExp):
            return ev(node.body) if ev(node.test) else ev(node.orelse)
        if isinstance(node, ast.Subscript):
            return ev(node.value)[ev(node.slice)]
        if isinstance(node, (ast.List, ast.Tuple)):
            items = [ev(e) for e in node.elts]
            return items if isinstance(node, ast.List) else tuple(items)
        if isinstance(node, ast.Dict):
            return {ev(k): ev(v) for k, v in zip(node.keys, node.values)}
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
            func = _SAFE_FUNCS.get(node.func.id)
            if func is None:
                raise NameError(f"Function not allowed: {node.func.id}")
            return func(*[ev(a) for a in node.args])
        raise ValueError(f"Expression element not allowed: {type(node).__name__}")

    return ev(tree)


# ---------------------------------------------------------------------------
# Step executors
# ---------------------------------------------------------------------------

def run_http_request(config: dict, ctx: Context) -> Any:
    """Execute an HTTP request and return parsed JSON (or raw text)."""
    if "url" not in config:
        raise WorkflowError("http_request step requires 'url'")
    method: str = config.get("method", "GET").upper()
    url: str = ctx.render(config["url"])
    headers: dict = {k: ctx.render(str(v)) for k, v in config.get("headers", {}).items()}
    params: Optional[dict] = ctx.render_value(config.get("params")) if config.get("params") else None
    body: Optional[Any] = ctx.render_value(config.get("body")) if config.get("body") is not None else None
    timeout: float = float(config.get("timeout", 15))

    logger.info("HTTP %s %s", method, url)
    response = httpx.request(method, url, headers=headers, params=params, json=body, timeout=timeout)
    response.raise_for_status()

    if "json" in response.headers.get("content-type", ""):
        return response.json()
    try:
        return response.json()
    except ValueError:
        return response.text


def run_transform(config: dict, ctx: Context) -> Any:
    """
    Transform context data.
    Modes: extract (dotted key path), template (Jinja2 string), expression (safe expression).
    """
    mode: str = config.get("mode", "extract")

    if mode == "extract":
        source: Any = ctx
        for key in config["path"].split("."):
            if isinstance(source, dict):
                if key not in source:
                    if "default" in config:
                        return config["default"]
                    raise KeyError(f"Path '{config['path']}' not found (missing '{key}')")
                source = source[key]
            elif isinstance(source, list) and key.lstrip("-").isdigit():
                source = source[int(key)]
            else:
                raise KeyError(f"Cannot traverse '{key}' on {type(source).__name__}")
        return source

    if mode == "template":
        return ctx.render(config["template"])

    if mode in ("expression", "python_expr"):
        return safe_eval(config["expression"], dict(ctx))

    raise ValueError(f"Unknown transform mode: {mode}")


def run_notify(config: dict, ctx: Context) -> str:
    """Send a notification via email or outbound webhook."""
    channel: str = config.get("channel", "webhook")

    if channel == "email":
        return _send_email(config, ctx)
    if channel == "webhook":
        return _send_webhook(config, ctx)

    raise ValueError(f"Unknown notify channel: {channel}")


def _require_env(*keys: str) -> dict[str, str]:
    missing = [k for k in keys if not os.getenv(k)]
    if missing:
        raise WorkflowError(f"Missing environment variables: {', '.join(missing)}")
    return {k: os.environ[k] for k in keys}


def _send_email(config: dict, ctx: Context) -> str:
    env = _require_env("SMTP_HOST", "SMTP_USER", "SMTP_PASS")
    smtp_port = int(os.getenv("SMTP_PORT", "587"))
    if "to" not in config or "body" not in config:
        raise WorkflowError("email notify requires 'to' and 'body'")

    msg = MIMEText(ctx.render(config["body"]), "plain", "utf-8")
    msg["Subject"] = ctx.render(config.get("subject", "Workflow Notification"))
    msg["From"] = os.getenv("SMTP_FROM", env["SMTP_USER"])
    msg["To"] = ctx.render(config["to"])

    with smtplib.SMTP(env["SMTP_HOST"], smtp_port, timeout=float(config.get("timeout", 20))) as server:
        server.starttls()
        server.login(env["SMTP_USER"], env["SMTP_PASS"])
        server.send_message(msg)

    logger.info("Email sent to %s", msg["To"])
    return f"Email delivered to {msg['To']}"


def _send_webhook(config: dict, ctx: Context) -> str:
    if "url" not in config:
        raise WorkflowError("webhook notify requires 'url'")
    url = ctx.render(config["url"])
    if not url.startswith(("http://", "https://")):
        raise WorkflowError(f"Invalid webhook URL: {url}")
    payload = ctx.render_value(config.get("payload", {}))
    resp = httpx.post(url, json=payload, timeout=float(config.get("timeout", 10)))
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


def validate_definition(definition: Any) -> None:
    """Fail fast on malformed workflow files instead of halfway through a run."""
    if not isinstance(definition, dict):
        raise WorkflowError("Workflow file must contain a mapping at the top level")
    steps = definition.get("steps")
    if not isinstance(steps, list) or not steps:
        raise WorkflowError("Workflow must define a non-empty 'steps' list")
    seen: set[str] = set()
    for i, step in enumerate(steps, 1):
        if not isinstance(step, dict):
            raise WorkflowError(f"Step #{i} must be a mapping")
        if step.get("type") not in STEP_HANDLERS:
            raise WorkflowError(f"Step #{i} has unknown type: {step.get('type')!r}")
        if step.get("on_failure", "abort") not in ("abort", "continue"):
            raise WorkflowError(f"Step #{i}: on_failure must be 'abort' or 'continue'")
        name = step.get("name", f"step_{i}")
        if name in seen:
            raise WorkflowError(f"Duplicate step name: {name}")
        seen.add(name)


def _should_run(step: dict, ctx: Context) -> bool:
    condition = step.get("when")
    if condition is None:
        return True
    return bool(safe_eval(str(condition), dict(ctx)))


def execute_step(step: dict, ctx: Context) -> StepResult:
    """Dispatch and execute a single workflow step, with optional retries."""
    name: str = step.get("name", "unnamed_step")
    step_type: str = step.get("type", "")
    output_key: Optional[str] = step.get("output_key")
    retries: int = max(0, int(step.get("retries", 0)))
    retry_delay: float = float(step.get("retry_delay", 1.0))

    handler = STEP_HANDLERS.get(step_type)
    if not handler:
        return StepResult(name, success=False, error=f"Unknown step type: {step_type}")

    t0 = time.perf_counter()
    last_error = ""
    for attempt in range(1, retries + 2):
        try:
            result = handler(step.get("config", {}), ctx)
            duration = (time.perf_counter() - t0) * 1000
            if output_key:
                ctx[output_key] = result
                logger.info("Step '%s' → ctx['%s'] = %s", name, output_key, str(result)[:80])
            return StepResult(name, True, output=result, duration_ms=round(duration, 2), attempts=attempt)
        except WorkflowError as exc:
            last_error = str(exc)  # configuration problem: retrying will not help
            break
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt <= retries:
                wait = retry_delay * (2 ** (attempt - 1))
                logger.warning("Step '%s' attempt %d failed (%s) — retrying in %.1fs", name, attempt, last_error, wait)
                time.sleep(wait)

    duration = (time.perf_counter() - t0) * 1000
    logger.error("Step '%s' failed: %s", name, last_error)
    return StepResult(name, False, error=last_error, duration_ms=round(duration, 2), attempts=attempt)


# ---------------------------------------------------------------------------
# Workflow runner
# ---------------------------------------------------------------------------

class WorkflowEngine:
    """Load and run YAML-defined workflows."""

    def __init__(self, workflows_dir: str = "workflows") -> None:
        self.workflows_dir = Path(workflows_dir)

    def load(self, name: str) -> dict:
        """Load a workflow by name or by path (with or without .yaml/.yml extension)."""
        candidates = [Path(name)] if Path(name).suffix in (".yaml", ".yml") else []
        candidates += [self.workflows_dir / name, self.workflows_dir / f"{name}.yaml", self.workflows_dir / f"{name}.yml"]
        path = next((p for p in candidates if p.is_file()), None)
        if path is None:
            raise FileNotFoundError(f"Workflow not found: {name} (looked in {self.workflows_dir})")
        with open(path, encoding="utf-8") as f:
            definition = yaml.safe_load(f)
        validate_definition(definition)
        return definition

    def run(self, workflow_name: str, initial_context: Optional[dict] = None) -> WorkflowResult:
        """Execute a workflow by name and return the aggregated result."""
        definition = self.load(workflow_name)
        wf_name: str = definition.get("name", workflow_name)
        steps: list[dict] = definition["steps"]

        # Workflow variables are defaults; values passed at runtime (--var) win.
        ctx = Context(definition.get("variables") or {})
        ctx.update(initial_context or {})

        logger.info("Starting workflow: %s (%d steps)", wf_name, len(steps))
        results: list[StepResult] = []

        for step in steps:
            try:
                if not _should_run(step, ctx):
                    logger.info("Skipping step '%s' (condition false)", step.get("name"))
                    continue
            except Exception as exc:
                results.append(StepResult(step.get("name", "unnamed_step"), False, error=f"Invalid 'when': {exc}"))
                break

            step_result = execute_step(step, ctx)
            results.append(step_result)

            if not step_result.success and step.get("on_failure", "abort") == "abort":
                logger.error("Aborting workflow '%s' at step '%s'.", wf_name, step_result.step_name)
                break

        overall = bool(results) and all(r.success for r in results)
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
    parser.add_argument("--validate", action="store_true", help="Only validate the workflow file, do not run it")
    args = parser.parse_args()

    initial: dict[str, str] = {}
    for kv in (args.var or []):
        if "=" not in kv:
            parser.error(f"--var expects KEY=VALUE, got: {kv}")
        k, v = kv.split("=", 1)
        initial[k] = v

    engine = WorkflowEngine(workflows_dir=args.workflows_dir)
    try:
        if args.validate:
            definition = engine.load(args.workflow)
            print(f"OK: '{definition.get('name', args.workflow)}' is valid ({len(definition['steps'])} steps).")
            raise SystemExit(0)
        result = engine.run(args.workflow, initial_context=initial)
    except (WorkflowError, FileNotFoundError, yaml.YAMLError) as exc:
        print(f"ERROR: {exc}")
        raise SystemExit(2)

    print(f"\n{'SUCCESS' if result.success else 'FAILED'}: {result.summary()}")
    for step in result.steps:
        icon = "✓" if step.success else "✗"
        retry_note = f", {step.attempts} attempts" if step.attempts > 1 else ""
        print(f"  {icon} {step.step_name} ({step.duration_ms:.0f}ms{retry_note})")
        if not step.success:
            print(f"    Error: {step.error}")

    raise SystemExit(0 if result.success else 1)


if __name__ == "__main__":
    main()
