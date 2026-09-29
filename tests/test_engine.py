import pytest

import engine
from engine import Context, WorkflowEngine, WorkflowError, safe_eval, validate_definition


def test_safe_eval_arithmetic_and_logic():
    assert safe_eval("price * qty + 1", {"price": 2, "qty": 3}) == 7
    assert safe_eval("a > 1 and b == 'x'", {"a": 2, "b": "x"}) is True
    assert safe_eval("'hi' if n else 'no'", {"n": 0}) == "no"
    assert safe_eval("len(items)", {"items": [1, 2, 3]}) == 3
    assert safe_eval("data['k'][0]", {"data": {"k": [9]}}) == 9


@pytest.mark.parametrize(
    "expr",
    [
        "__import__('os').system('echo hi')",
        "().__class__.__bases__",
        "open('x')",
        "[x for x in range(3)]",
        "lambda: 1",
        "2 ** 100000",
    ],
)
def test_safe_eval_blocks_dangerous_expressions(expr):
    with pytest.raises((ValueError, NameError)):
        safe_eval(expr, {})


def test_render_value_keeps_types_and_quotes():
    ctx = Context(name='He said "hi"', n=3)
    out = ctx.render_value({"text": "{{ name }}", "count": 5, "list": ["{{ n }}", True]})
    assert out == {"text": 'He said "hi"', "count": 5, "list": ["3", True]}


def test_validate_definition_rejects_bad_files():
    with pytest.raises(WorkflowError):
        validate_definition({"steps": []})
    with pytest.raises(WorkflowError):
        validate_definition({"steps": [{"type": "nope"}]})
    with pytest.raises(WorkflowError):
        validate_definition({"steps": [{"name": "a", "type": "transform"}, {"name": "a", "type": "transform"}]})


def _write(tmp_path, text):
    (tmp_path / "wf.yaml").write_text(text, encoding="utf-8")
    return WorkflowEngine(workflows_dir=str(tmp_path))


def test_run_transform_pipeline_and_var_override(tmp_path):
    eng = _write(
        tmp_path,
        """
name: t
variables: {a: 2, label: default}
steps:
  - {name: double, type: transform, output_key: b, config: {mode: expression, expression: "int(a) * 2"}}
  - {name: msg, type: transform, output_key: m, config: {mode: template, template: "{{ label }}={{ b }}"}}
""",
    )
    result = eng.run("wf", initial_context={"a": "5", "label": "cli"})
    assert result.success
    assert result.steps[-1].output == "cli=10"


def test_when_condition_skips_step(tmp_path):
    eng = _write(
        tmp_path,
        """
steps:
  - {name: skip, type: transform, when: "False", output_key: x, config: {mode: template, template: "no"}}
  - {name: run, type: transform, output_key: y, config: {mode: template, template: "yes"}}
""",
    )
    result = eng.run("wf")
    assert [s.step_name for s in result.steps] == ["run"]


def test_retries_then_continue(tmp_path, monkeypatch):
    calls = {"n": 0}

    def flaky(config, ctx):
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("temporary")
        return "ok"

    monkeypatch.setitem(engine.STEP_HANDLERS, "transform", flaky)
    monkeypatch.setattr(engine.time, "sleep", lambda s: None)
    eng = _write(tmp_path, "steps:\n  - {name: f, type: transform, retries: 2}\n")
    result = eng.run("wf")
    assert result.success and result.steps[0].attempts == 3


def test_abort_stops_workflow(tmp_path):
    eng = _write(
        tmp_path,
        """
steps:
  - {name: bad, type: transform, config: {mode: extract, path: missing.key}}
  - {name: never, type: transform, config: {mode: template, template: x}}
""",
    )
    result = eng.run("wf")
    assert not result.success
    assert len(result.steps) == 1


def test_email_without_env_fails_cleanly(monkeypatch):
    for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASS"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(WorkflowError, match="SMTP_HOST"):
        engine._send_email({"to": "a@b.c", "body": "x"}, Context())
