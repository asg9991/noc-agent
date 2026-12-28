"""Audit tests: append-only JSONL log, no network, with tmp_path."""

import json

from l2agent.audit import log_decision


def test_registro_lleva_quien_que_cuando_y_resultado(tmp_path):
    log = tmp_path / "audit.jsonl"
    record = log_decision(
        log, actor="guard", action="query_problems", channel="lab", result="ok"
    )
    assert record["actor"] == "guard"
    assert record["action"] == "query_problems"
    assert record["channel"] == "lab"
    assert record["result"] == "ok"
    assert "ts" in record  # when, ISO-8601
    lineas = log.read_text(encoding="utf-8").strip().split("\n")
    assert len(lineas) == 1
    assert json.loads(lineas[0])["action"] == "query_problems"


def test_segunda_llamada_agrega_sin_reescribir(tmp_path):
    log = tmp_path / "audit.jsonl"
    log_decision(log, actor="a", action="first", channel="lab", result="ok")
    log_decision(
        log, actor="a", action="second", channel="lab", result="error",
        detail={"reason": "hub timeout"},
    )
    lineas = log.read_text(encoding="utf-8").strip().split("\n")
    assert len(lineas) == 2
    segunda = json.loads(lineas[1])
    assert segunda["result"] == "error"
    assert segunda["detail"] == {"reason": "hub timeout"}


def test_informe_agrega_por_nivel(tmp_path):
    """P11: the per-level distribution report aggregates routing traces."""
    from l2agent.audit import routing_report
    log = tmp_path / "audit.jsonl"
    log_decision(log, actor="ana", action="route", channel="lab",
                 result="L0", detail={"handler": "handle_estado", "text": "x"})
    log_decision(log, actor="ana", action="route", channel="lab",
                 result="L0", detail={"handler": "handle_estado", "text": "y"})
    log_decision(log, actor="juan", action="route", channel="mail",
                 result="L2", detail={"handler": "run_loop", "text": "z"})
    log_decision(log, actor="ana", action="final_response", channel="lab",
                 result="ok")  # noise: not a routing decision
    r = routing_report(log)
    assert r["total"] == 3
    assert r["levels"] == {"L0": 2, "L2": 1}
    assert r["handlers"] == {"handle_estado": 2, "run_loop": 1}
    assert r["actors"] == {"ana": 2, "juan": 1}
    r_mes = routing_report(log, since="2099-01-01")
    assert r_mes["total"] == 0
