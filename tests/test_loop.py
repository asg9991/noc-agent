"""Loop tests: workflow with fake model and fake client. Zero tokens, zero network."""

import json

from l2agent.loop import MAX_ITERS, run_loop


class FakeModel:
    """Toy model: returns scripted steps according to history."""

    def __init__(self, steps):
        self.steps = steps

    def decide(self, goal, history):
        i = min(len(history), len(self.steps) - 1)
        return self.steps[i]


class FakeMCP:
    def __init__(self, payload=None, error=None):
        self.payload = payload
        self.error = error
        self.calls = []

    def call_tool(self, name, args=None):
        self.calls.append((name, args or {}))
        if self.error is not None:
            raise self.error
        return self.payload


def test_camino_feliz_pregunta_accion_respuesta(tmp_path):
    log = tmp_path / "audit.jsonl"
    model = FakeModel(
        [
            {"thought": "Need to see active problems",
             "action": {"tool": "problem_active_get", "args": {}}},
            {"thought": "I have data", "answer": "There are 2 active problems."},
        ]
    )
    fake = FakeMCP(payload=[{"name": "High CPU"}, {"name": "Disk full"}])
    out = run_loop("any alerts?", model=model, client=fake, audit_path=log)
    assert out == "There are 2 active problems."
    assert fake.calls == [("problem_active_get", {})]
    assert log.exists()  # the run left a trace


def test_tool_denegada_no_llega_al_cliente(tmp_path):
    log = tmp_path / "audit.jsonl"
    model = FakeModel(
        [
            {"thought": "I am going to create a host",
             "action": {"tool": "host_create", "args": {"host": "x"}}},
            {"thought": "I can't", "answer": "Creating hosts is not allowed."},
        ]
    )
    fake = FakeMCP(payload="should never be seen")
    out = run_loop("create a host", model=model, client=fake, audit_path=log)
    assert out == "Creating hosts is not allowed."
    assert fake.calls == []  # stopped before the boundary
    assert "denied" in log.read_text(encoding="utf-8")


def test_error_de_transporte_llega_como_texto_al_modelo(tmp_path):
    log = tmp_path / "audit.jsonl"
    visto = {}

    class Espia(FakeModel):
        def decide(self, goal, history):
            if history:
                visto["obs"] = history[-1]["observation"]
                return {"thought": "failed", "answer": "The hub is not responding."}
            return self.steps[0]

    model = Espia([{"thought": "checking",
                    "action": {"tool": "problem_active_get", "args": {}}}])
    fake = FakeMCP(error=RuntimeError("hub down"))
    out = run_loop("any alerts?", model=model, client=fake, audit_path=log)
    assert out == "The hub is not responding."
    assert visto["obs"].startswith("error:")


def test_tope_de_iteraciones_corta(tmp_path):
    log = tmp_path / "audit.jsonl"

    class Variado(FakeModel):
        def decide(self, goal, history):
            # Different actions each turn: no repetition, only the cap.
            return {"thought": "continuing",
                    "action": {"tool": "history_get",
                               "args": {"itemid": str(len(history))}}}

    model = Variado([])
    fake = FakeMCP(payload=[1, 2, 3])
    out = run_loop("give me history", model=model, client=fake,
                   audit_path=log, max_iters=3)
    assert "3 iteration cap" in out
    assert len(fake.calls) == 3


def test_accion_repetida_corta_antes_del_tope(tmp_path):
    log = tmp_path / "audit.jsonl"
    model = FakeModel(
        [{"thought": "again", "action": {"tool": "history_get", "args": {}}}]
    )
    fake = FakeMCP(payload=[1])
    out = run_loop("give me history", model=model, client=fake,
                   audit_path=log, max_iters=MAX_ITERS)
    assert "repeating" in out  # repeated the same action: possible loop
    assert len(fake.calls) == 1  # stopped on the 2nd, did not consume all 5


def test_modelo_sin_decision_corta(tmp_path):
    log = tmp_path / "audit.jsonl"
    model = FakeModel([{"thought": "I don't know"}])
    out = run_loop("hello", model=model, client=FakeMCP(), audit_path=log)
    assert "without a decision" in out


def test_loop_inicializa_sesion_si_el_cliente_sabe(tmp_path):
    log = tmp_path / "audit.jsonl"

    class ConSesion(FakeMCP):
        def __init__(self):
            super().__init__(payload=[])
            self.inits = 0

        def initialize(self):
            self.inits += 1
            return "lab-session"

    model = FakeModel([{"thought": "ready", "answer": "nothing active."}])
    fake = ConSesion()
    out = run_loop("any alerts?", model=model, client=fake, audit_path=log)
    assert out == "nothing active."
    assert fake.inits == 1  # handshake once, before the loop


def test_respuesta_final_registra_usage_del_modelo(tmp_path):
    log = tmp_path / "audit.jsonl"

    class ConUsage(FakeModel):
        usage_total = {"prompt_tokens": 10, "completion_tokens": 5}

    model = ConUsage([{"thought": "ready", "answer": "ok"}])
    run_loop("hello", model=model, client=FakeMCP(), audit_path=log)
    records = [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines()]
    final = [r for r in records if r["action"] == "final_response"][0]
    assert final["detail"]["usage"] == {"prompt_tokens": 10, "completion_tokens": 5}
