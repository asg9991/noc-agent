"""Router tests: fake client, no network."""

import json

import pytest

from agent.router import L2_NO_MODEL, classify_l1, handle_l2, route, route_l0


class FakeClient:
    def get_version(self):
        return "7.4.13"

    def get_problems(self, limit=20):
        return [
            {
                "eventid": "123",
                "name": "High CPU on lab-host",
                "severity": "4",
                "clock": "1700000000",
                "objectid": "1",
            }
        ][:limit]

    def get_hosts(self, limit=20):
        return [{"hostid": "1", "host": "lab-host", "name": "lab-host", "status": "0"}]


def test_l0_exact_estado(tmp_path):
    level, text = route("estado", FakeClient(), actor="ana", channel="lab",
                        audit_path=tmp_path / "audit.jsonl")
    assert level == "L0"
    assert "7.4.13" in text


def test_l0_exact_ack(tmp_path):
    level, text = route("ack", FakeClient(), actor="ana", channel="lab",
                        audit_path=tmp_path / "audit.jsonl")
    assert level == "L0"
    assert "High CPU" in text


def test_l1_keyword_routes_to_l0_handler(tmp_path):
    assert route_l0("hay alertas nuevas?") is None  # not an exact command
    assert classify_l1("hay alertas nuevas?") is not None
    level, text = route("hay alertas nuevas?", FakeClient(), actor="ana", channel="lab",
                        audit_path=tmp_path / "audit.jsonl")
    assert level == "L1"
    assert "High CPU" in text


def test_l2_sin_modelo_avisa_en_vez_de_romper(monkeypatch, tmp_path):
    monkeypatch.delenv("LLM_MODEL", raising=False)
    level, text = route("correlate root cause with runbooks", FakeClient(), actor="ana", channel="lab",
                        audit_path=tmp_path / "audit.jsonl")
    assert level == "L2"
    assert text == L2_NO_MODEL


class FakeModel:
    def __init__(self, steps):
        self.steps = steps

    def decide(self, goal, history):
        i = min(len(history), len(self.steps) - 1)
        return self.steps[i]


class FakeMCP:
    def __init__(self, payload=None):
        self.payload = payload
        self.calls = []

    def call_tool(self, name, args=None):
        self.calls.append((name, args or {}))
        return self.payload


def test_l2_con_fakes_corre_el_loop(tmp_path):
    model = FakeModel(
        [
            {"thought": "I see problems",
             "action": {"tool": "problem_active_get", "args": {}}},
            {"thought": "ready", "answer": "There are 2 active problems."},
        ]
    )
    fake = FakeMCP(payload=[{"name": "High CPU"}, {"name": "Disk full"}])
    log = tmp_path / "audit.jsonl"
    text = handle_l2("any alerts?", actor="ana", channel="lab", model=model, client=fake, audit_path=log)
    assert text == "There are 2 active problems."
    assert fake.calls == [("problem_active_get", {})]
    assert log.exists()


def test_l1_matchea_los_ejemplos_publicados():
    for texto in ("hay alertas?", "problemas", "versión",
                  "¿cómo está el zabbix?"):
        assert classify_l1(texto) is not None, texto


def test_l1_no_matchea_subcadenas_de_palabras():
    # Whole-word matching: 'ack' does not live inside 'backup', and other
    # longer words containing 'estado' as a substring do not trigger it.
    assert classify_l1("se hizo el backup nocturno") is None
    assert classify_l1("¿cuándo se instaló la estación?") is None
    assert classify_l1("la estadística del mes") is None


def test_handle_l2_propaga_actor_y_canal_al_audit(tmp_path):
    """P10: the real identity reaches run_loop and stays in every record."""
    import json
    model = FakeModel(
        [{"thought": "ok", "answer": "ready."}]
    )
    fake = FakeMCP(payload=[])
    log = tmp_path / "audit.jsonl"
    handle_l2("question", model=model, client=fake, audit_path=log,
              actor="ana", channel="mail")
    lineas = [json.loads(x) for x in
              log.read_text(encoding="utf-8").splitlines()]
    assert lineas and all(l["actor"] == "ana" for l in lineas)
    assert all(l["channel"] == "mail" for l in lineas)


def test_route_lleva_actor_y_canal_al_l2(monkeypatch):
    visto = {}

    def fake_handle_l2(text, **kw):
        visto.update(kw)
        return "ok"

    monkeypatch.setattr("agent.router.handle_l2", fake_handle_l2)
    nivel, _ = route("explain the root cause of everything", FakeClient(),
                     actor="ana", channel="mail")
    assert nivel == "L2"
    assert visto["actor"] == "ana" and visto["channel"] == "mail"


def test_cli_estampa_actor_real_en_audit(tmp_path):
    """P10: the CLI origin no longer writes a fixed actor "l2"."""
    import json
    from l2agent.main import main as l2_cli_main
    model = FakeModel([{"thought": "ok", "answer": "ready."}])
    fake = FakeMCP(payload=[])
    log = tmp_path / "audit.jsonl"
    rc = l2_cli_main(["question", "--actor", "juan", "--audit", str(log)],
                     client=fake, model=model)
    assert rc == 0
    lineas = [json.loads(x) for x in
              log.read_text(encoding="utf-8").splitlines()]
    assert lineas and all(l["actor"] == "juan" for l in lineas)


def test_cli_actor_por_env_noc_actor(tmp_path, monkeypatch):
    import json
    from l2agent.main import main as l2_cli_main
    monkeypatch.setenv("NOC_ACTOR", "night-guard")
    model = FakeModel([{"thought": "ok", "answer": "ready."}])
    fake = FakeMCP(payload=[])
    log = tmp_path / "audit.jsonl"
    l2_cli_main(["question", "--audit", str(log)], client=fake, model=model)
    lineas = [json.loads(x) for x in
              log.read_text(encoding="utf-8").splitlines()]
    assert lineas and all(l["actor"] == "night-guard" for l in lineas)


def test_origenes_distintos_dejan_actor_distinto(tmp_path):
    """P10 (verification criterion): same question, two origins, two actors."""
    import json
    from l2agent.main import main as l2_cli_main
    log = tmp_path / "audit.jsonl"
    model = FakeModel([{"thought": "ok", "answer": "ready."}])
    l2_cli_main(["question", "--actor", "juan", "--audit", str(log)],
                client=FakeMCP(payload=[]), model=model)
    handle_l2("question", model=FakeModel([{"thought": "ok", "answer": "yes."}]),
              client=FakeMCP(payload=[]), audit_path=log,
              actor="ana", channel="mail")
    actores = {json.loads(x)["actor"] for x in
               log.read_text(encoding="utf-8").splitlines()}
    assert actores == {"juan", "ana"}


def _route_records(log):
    import json
    return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()
            if json.loads(x).get("action") == "route"]


def test_route_deja_traza_por_nivel(tmp_path, monkeypatch):
    """P11: every routing decision is recorded with its level (§5)."""
    log = tmp_path / "audit.jsonl"
    route("estado", FakeClient(), actor="ana", channel="lab", audit_path=log)
    route("hay alertas nuevas?", FakeClient(), actor="ana", channel="lab", audit_path=log)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    route("explain the root cause of everything", FakeClient(), actor="ana",
          channel="lab", audit_path=log)
    regs = _route_records(log)
    assert [r["result"] for r in regs] == ["L0", "L1", "L2"]
    assert [r["detail"]["handler"] for r in regs] == [
        "handle_estado", "handle_ack", "run_loop"]
    assert all(r["actor"] == "ana" for r in regs)


def test_main_cli_registra_decision_l2(tmp_path):
    import json
    from l2agent.main import main as l2_cli_main
    model = FakeModel([{"thought": "ok", "answer": "ready."}])
    log = tmp_path / "audit.jsonl"
    l2_cli_main(["question", "--actor", "juan", "--audit", str(log)],
                client=FakeMCP(payload=[]), model=model)
    regs = _route_records(log)
    assert regs and regs[0]["result"] == "L2"
    assert regs[0]["detail"]["handler"] == "run_loop"
    assert regs[0]["detail"]["text"] == "question"


def test_cli_actor_default_usa_identidad_del_kernel(tmp_path, monkeypatch):
    """P11: the default is NOT $USER (spoofable) but the real process owner."""
    import json
    import os
    import pwd
    from l2agent.main import main as l2_cli_main
    monkeypatch.delenv("NOC_ACTOR", raising=False)
    monkeypatch.setenv("USER", "intruder")
    model = FakeModel([{"thought": "ok", "answer": "ready."}])
    log = tmp_path / "audit.jsonl"
    l2_cli_main(["question", "--audit", str(log)],
                client=FakeMCP(payload=[]), model=model)
    lineas = [json.loads(x) for x in
              log.read_text(encoding="utf-8").splitlines()]
    esperado = pwd.getpwuid(os.getuid()).pw_name
    assert lineas and all(l["actor"] == esperado for l in lineas)
    assert all(l["actor"] != "intruder" for l in lineas)


# --- JD#2 info rows: mandatory identity, traces, totals (B-6..B-9/A-4) ---


def test_identidad_es_obligatoria():
    """B-7: route()/handle_l2 do not fabricate identity — without explicit
    actor/channel, immediate error (before: silent default 'l2'/'lab')."""
    from agent.router import route, handle_l2
    with pytest.raises(TypeError):
        route("estado", FakeClient())
    with pytest.raises(TypeError):
        handle_l2("hello", model=None, client=None)


def test_traza_cli_se_escribe_antes_de_fallar_por_modelo(tmp_path,
                                                         monkeypatch):
    """B-5: the CLI's L2 attempt stays in the audit even if building the
    model fails (before: 0 records)."""
    from l2agent.main import main as l2main
    monkeypatch.delenv("LLM_MODEL", raising=False)
    log = tmp_path / "audit.jsonl"
    with pytest.raises(SystemExit):
        l2main(["goal", "--audit", str(log)])
    assert log.exists() and '"route"' in log.read_text(encoding="utf-8")


def test_min_interval_malo_da_error_amable(tmp_path, monkeypatch):
    """B-10: malformed LLM_MIN_INTERVAL_S exits with a clear message (exit 2),
    not with a raw traceback."""
    from l2agent.main import main as l2main
    monkeypatch.setenv("LLM_MODEL", "m")
    monkeypatch.setenv("LLM_MIN_INTERVAL_S", "not-a-number")
    with pytest.raises(SystemExit) as exc:
        l2main(["goal", "--audit", str(tmp_path / "a.jsonl")])
    assert exc.value.code == 2


def test_actor_source_queda_en_el_audit(tmp_path, monkeypatch):
    """B-6: the identity chain leaves the SOURCE in the audit —
    self-declared (NOC_ACTOR) is distinguishable from authenticated (kernel)."""
    from l2agent.main import main as l2main
    monkeypatch.setenv("NOC_ACTOR", "intruder")
    monkeypatch.delenv("LLM_MIN_INTERVAL_S", raising=False)
    log = tmp_path / "audit.jsonl"
    l2main(["hello", "--audit", str(log)], model=FakeModel([]),
           client=FakeClient())
    records = [json.loads(x) for x in
               log.read_text(encoding="utf-8").splitlines()]
    record = next(r for r in records if r["action"] == "route")
    assert record["actor"] == "intruder"
    assert record["detail"]["actor_source"] == "env"


def test_estado_reporta_muestra_cuando_trunca(tmp_path):
    """B-8: if the fetch reached the limit, the count is reported as a sample
    ('100+'), not as an exact total (before: under-reaction to incidents)."""
    from agent.router import route

    class Big:
        def get_version(self):
            return "7.4"

        def get_problems(self, limit=100):
            return [{"name": "x"}] * limit

        def get_hosts(self, limit=100):
            return [{"host": "h"}] * limit

    level, text = route("estado", Big(), actor="ana", channel="lab",
                        audit_path=str(tmp_path / "a.jsonl"))
    assert level == "L0"
    assert "hosts: 100+" in text and "active problems: 100+" in text


def test_l1_empates_van_a_estado(tmp_path):
    """A-4: ambiguous queries (ack and status family at once) resolve by
    declared rule toward the status summary, not by table order."""
    from agent.router import route
    log = str(tmp_path / "a.jsonl")
    for q in ("estado de los problemas", "problemas del estado",
              "alerta de estado"):
        level, text = route(q, FakeClient(), actor="ana", channel="lab",
                            audit_path=log)
        assert level == "L1"
        assert "Zabbix" in text, f"{q!r} must go to handle_estado, got: {text}"


def test_route_propaga_role_y_on_denied(tmp_path, monkeypatch):
    """B-9: route() exposes role/on_denied and passes them to handle_l2."""
    import agent.router as r
    seen = {}
    real = r.handle_l2

    def spy(text, **kw):
        seen.update(kw)
        return "ok"

    monkeypatch.setattr(r, "handle_l2", spy)
    level, _ = route("explain the root cause of everything", FakeClient(),
                     actor="ana", channel="lab", role="technician",
                     on_denied=lambda *_: None,
                     audit_path=str(tmp_path / "a.jsonl"))
    assert level == "L2"
    assert seen["role"] == "technician" and seen["on_denied"] is not None


def test_min_interval_malo_igual_deja_traza(tmp_path, monkeypatch):
    """B-5+B-10: a configuration failure is also a recorded decision."""
    from l2agent.main import main as l2main
    monkeypatch.setenv("LLM_MODEL", "m")
    monkeypatch.setenv("LLM_MIN_INTERVAL_S", "not-a-number")
    log = tmp_path / "audit.jsonl"
    with pytest.raises(SystemExit) as exc:
        l2main(["goal", "--audit", str(log)])
    assert exc.value.code == 2
    assert '"route"' in log.read_text(encoding="utf-8")


def test_identidad_parcial_o_vacia_tambien_es_typeerror():
    """B-7: neither actor without channel nor empty string fabricate identity."""
    from agent.router import route
    with pytest.raises(TypeError):
        route("estado", FakeClient(), actor="ana")
    with pytest.raises(TypeError):
        route("estado", FakeClient(), actor="", channel="lab")
