"""L2 error classification: expired credential vs transient + alarm.

Classification is pure (text/exception type): zero network, zero tokens.
"""

import json

from l2agent import errors
from l2agent.loop import run_loop


class FakeModel:
    def __init__(self, steps):
        self.steps = steps

    def decide(self, goal, history):
        i = min(len(history), len(self.steps) - 1)
        return self.steps[i]


class FakeMCP:
    def __init__(self, payload=None, error=None, init_error=None):
        self.payload = payload
        self.error = error
        self.init_error = init_error

    def initialize(self):
        if self.init_error is not None:
            raise self.init_error
        return "fake-session"

    def call_tool(self, name, args=None):
        if self.error is not None:
            raise self.error
        return self.payload


def test_auth_por_not_authorized():
    assert errors.classify(RuntimeError("Not authorized")) == "auth"


def test_auth_por_401_y_token_invalido():
    assert errors.classify(RuntimeError("401 Unauthorized")) == "auth"
    assert errors.classify(RuntimeError("invalid token")) == "auth"


def test_transitorio_por_timeout_conexion_y_429():
    assert errors.classify(TimeoutError("request timed out")) == "transient"
    assert errors.classify(ConnectionError("hub down: connection refused")) == "transient"
    assert errors.classify(RuntimeError("429 Too Many Requests")) == "transient"


def test_generico_sigue_unknown():
    # "hub down" with no more data cannot be classified: nothing is invented.
    assert errors.classify(RuntimeError("hub down")) == "unknown"


def test_codigos_son_tokens_completos_no_subcadenas():
    # "build 4014" is not 401; "5000 items" is not 500; "disconnect" is not connection.
    assert errors.classify(RuntimeError("build 4014 fails")) == "unknown"
    assert errors.classify(RuntimeError("5000 items in the queue")) == "unknown"
    assert errors.classify(RuntimeError("unexpected peer disconnect")) == "unknown"


def test_loop_marca_error_auth_en_audit_y_observacion(tmp_path):
    log = tmp_path / "audit.jsonl"
    model = FakeModel(
        [
            {"thought": "checking",
             "action": {"tool": "problem_active_get", "args": {}}},
            {"thought": "no credential", "answer": "No hub access."},
        ]
    )
    fake = FakeMCP(error=RuntimeError("Not authorized"))
    out = run_loop("any alerts?", model=model, client=fake, audit_path=log)
    assert out == "No hub access."
    records = [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines()]
    tool_rec = [r for r in records if r["action"] == "problem_active_get"][0]
    assert tool_rec["result"] == "error_auth"
    assert tool_rec["detail"]["observation"].startswith("error_auth:")


def test_loop_marca_transitorio_en_audit(tmp_path):
    log = tmp_path / "audit.jsonl"
    model = FakeModel(
        [
            {"thought": "checking",
             "action": {"tool": "problem_active_get", "args": {}}},
            {"thought": "down", "answer": "The hub is not responding."},
        ]
    )
    fake = FakeMCP(error=TimeoutError("request timed out"))
    run_loop("any alerts?", model=model, client=fake, audit_path=log)
    records = [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines()]
    tool_rec = [r for r in records if r["action"] == "problem_active_get"][0]
    assert tool_rec["result"] == "error_transient"


def test_loop_error_generico_sigue_error_compatible(tmp_path):
    # Old contract intact: unclassifiable errors still start with "error:".
    log = tmp_path / "audit.jsonl"
    model = FakeModel(
        [
            {"thought": "checking",
             "action": {"tool": "problem_active_get", "args": {}}},
            {"thought": "failed", "answer": "Failed."},
        ]
    )
    fake = FakeMCP(error=RuntimeError("hub down"))
    run_loop("any alerts?", model=model, client=fake, audit_path=log)
    records = [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines()]
    tool_rec = [r for r in records if r["action"] == "problem_active_get"][0]
    assert tool_rec["result"] == "error"


def test_loop_modelo_con_credencial_rota_da_alarma(tmp_path):
    log = tmp_path / "audit.jsonl"

    class ModeloRoto(FakeModel):
        def decide(self, goal, history):
            raise RuntimeError("401 Unauthorized")

    out = run_loop("hello", model=ModeloRoto([]), client=FakeMCP(),
                   audit_path=log)
    assert "alarm" in out
    records = [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines()]
    assert records[0]["result"] == "error_auth"


def test_handshake_con_credencial_rota_da_alarma(tmp_path):
    log = tmp_path / "audit.jsonl"
    model = FakeModel([{"thought": "ready", "answer": "nothing."}])
    fake = FakeMCP(init_error=RuntimeError("Not authorized"))
    out = run_loop("any alerts?", model=model, client=fake, audit_path=log)
    assert "alarm" in out
    records = [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines()]
    assert records[0]["action"] == "hub_handshake"
    assert records[0]["result"] == "error_auth"


def test_handshake_caido_es_transitorio_sin_alarma(tmp_path):
    log = tmp_path / "audit.jsonl"
    model = FakeModel([{"thought": "ready", "answer": "nothing."}])
    fake = FakeMCP(init_error=TimeoutError("connect timed out"))
    out = run_loop("any alerts?", model=model, client=fake, audit_path=log)
    assert "alarm" not in out
    records = [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines()]
    assert records[0]["result"] == "error_transient"
