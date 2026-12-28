"""Retention and rotation of artifacts with client data (P9).

Policy under test: every artifact with plaintext client data has bounded
lifetime — audit rotates by size and prunes by age, outbox prunes by age,
watch.db prunes old sweeps and old inactive observations. The hard rule:
an active observation is never deleted (otherwise the problem would ring
again as NEW).
"""

from __future__ import annotations

import json
import sqlite3
import time

import pytest

from l2agent import retention, watch

NOW = time.time()
DAY = 86400.0


def _audit_line(ts_iso: str) -> str:
    return json.dumps({"ts": ts_iso, "actor": "l2", "action": "x",
                       "channel": "lab", "result": "ok", "detail": {}})


def _iso(epoch: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def test_prune_audit_borra_lineas_viejas_y_conserva_recientes(tmp_path):
    log = tmp_path / "audit.jsonl"
    log.write_text(
        _audit_line(_iso(NOW - 200 * DAY)) + "\n"
        + _audit_line(_iso(NOW - 10 * DAY)) + "\n"
        + _audit_line(_iso(NOW)) + "\n",
        encoding="utf-8")

    r = retention.prune_audit(log, max_age_days=90, now=NOW)

    left = [x for x in log.read_text(encoding="utf-8").splitlines()
            if '"retention_prune"' not in x]  # the pruning record does not
    assert len(left) == 2                     # count as a retained line
    assert r == {"kept": 2, "dropped": 1, "rotated": None, "files_removed": 0,
                 "skipped_symlinks": []}


def test_prune_audit_conserva_lineas_no_parseables(tmp_path):
    log = tmp_path / "audit.jsonl"
    log.write_text("this is not json\n"
                   + _audit_line(_iso(NOW)) + "\n", encoding="utf-8")

    r = retention.prune_audit(log, max_age_days=90, now=NOW)

    assert log.read_text(encoding="utf-8").splitlines()[0] == "this is not json"
    assert r["kept"] == 2 and r["dropped"] == 0


def test_prune_audit_rota_por_tamano_y_conserva_historial(tmp_path):
    log = tmp_path / "audit.jsonl"
    log.write_text(_audit_line(_iso(NOW)) + "\n", encoding="utf-8")

    r = retention.prune_audit(log, max_age_days=90, max_bytes=10, now=NOW)

    rotated = list(tmp_path.glob("audit.jsonl.2*"))
    assert r["rotated"] is not None and len(rotated) == 1
    # the full history stays in the rotated file; the current one starts empty
    assert rotated[0].read_text(encoding="utf-8").count("\n") == 1
    assert not log.exists() or log.read_text(encoding="utf-8") == ""


def test_prune_audit_respeta_tope_de_archivos_rotados(tmp_path):
    for i in range(3):
        (tmp_path / f"audit.jsonl.2026010{i + 1}T000000Z").write_text(
            _audit_line(_iso(NOW)) + "\n", encoding="utf-8")
    log = tmp_path / "audit.jsonl"
    log.write_text(_audit_line(_iso(NOW)) + "\n", encoding="utf-8")

    r = retention.prune_audit(log, max_age_days=90, max_bytes=10,
                              keep_rotated=2, now=NOW)

    left = sorted(p.name for p in tmp_path.glob("audit.jsonl.2*"))
    assert len(left) == 2 and left[-1] == r["rotated"]
    assert r["files_removed"] == 2  # 3 prior + the current rotated → 4, 2 remain


def test_nombre_con_salto_de_linea_final_no_es_tratado_como_rotado(tmp_path):
    # A trailing \n is never emitted by rotation; if the anchor accepted a
    # name like that, pruning would count it as rotated and could delete it.
    log = tmp_path / "audit.jsonl"
    log.write_text(_audit_line(_iso(NOW)) + "\n", encoding="utf-8")
    impostor = tmp_path / "audit.jsonl.20260101T000000Z\n"
    impostor.write_text(_audit_line(_iso(NOW)) + "\n", encoding="utf-8")

    r = retention.prune_audit(log, max_age_days=90, now=NOW, keep_rotated=999)

    assert retention._rotated_re(log.name).match(impostor.name) is None
    assert impostor.exists()
    assert r["files_removed"] == 0


def test_prune_outbox_poda_lineas_y_cooldown(tmp_path):
    outbox = tmp_path / "outbox.jsonl"
    with outbox.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": NOW - 200 * DAY, "kind": "alarm",
                             "eventid": "old"}) + "\n")
        fh.write(json.dumps({"ts": NOW - 10 * DAY, "kind": "alarm",
                             "eventid": "recent"}) + "\n")
    cpath = tmp_path / "outbox.jsonl.cooldown.json"
    cpath.write_text(json.dumps({"old": NOW - 200 * DAY,
                                 "recent": NOW}), encoding="utf-8")

    r = retention.prune_outbox(outbox, max_age_days=90, now=NOW)

    assert r == {"kept": 1, "dropped": 1, "cooldown_dropped": 1, "overflow_dropped": 0,
                 "skipped_symlinks": []}
    assert "recent" in outbox.read_text(encoding="utf-8")
    assert "old" not in outbox.read_text(encoding="utf-8")
    assert json.loads(cpath.read_text(encoding="utf-8")) == {"recent": NOW}


def test_prune_db_nunca_borra_observaciones_activas(tmp_path):
    db = tmp_path / "watch.db"
    conn = sqlite3.connect(db)
    conn.executescript(watch.SCHEMA)
    conn.execute(
        "INSERT INTO observations (eventid, host, severity, first_seen,"
        " last_seen, status) VALUES ('alive', 'h', 'High', ?, ?, 'active')",
        (NOW - 400 * DAY, NOW - 400 * DAY))
    conn.execute(
        "INSERT INTO observations (eventid, host, severity, first_seen,"
        " last_seen, status) VALUES ('dead', 'h', 'High', ?, ?,"
        " 'inactive')", (NOW - 400 * DAY, NOW - 400 * DAY))
    conn.commit()
    conn.close()

    r = retention.prune_db(db, max_age_days=90, now=NOW)

    conn = sqlite3.connect(db)
    left = {row[0] for row in conn.execute(
        "SELECT eventid FROM observations")}
    conn.close()
    assert left == {"alive"}
    assert r == {"sweeps_dropped": 0, "observations_dropped": 1,
                 "skipped_symlinks": []}


def test_prune_db_poda_sweeps_viejos(tmp_path):
    db = tmp_path / "watch.db"
    conn = sqlite3.connect(db)
    conn.executescript(watch.SCHEMA)
    for age in (200 * DAY, 10 * DAY):
        conn.execute(
            "INSERT INTO sweeps (ts, active_count) VALUES (?, 1)",
            (NOW - age,))
    conn.commit()
    conn.close()

    r = retention.prune_db(db, max_age_days=90, now=NOW)

    assert r == {"sweeps_dropped": 1, "observations_dropped": 0,
                 "skipped_symlinks": []}


def test_archivos_ausentes_no_fallan(tmp_path):
    assert retention.prune_audit(tmp_path / "no.jsonl", now=NOW)["kept"] == 0
    assert retention.prune_outbox(tmp_path / "no.jsonl", now=NOW)["kept"] == 0
    assert retention.prune_db(tmp_path / "no.db", now=NOW) == {
        "sweeps_dropped": 0, "observations_dropped": 0, "skipped_symlinks": []}


def test_main_de_punta_a_punta(tmp_path, capsys):
    """The full procedure: a single command prunes all three artifacts."""
    log = tmp_path / "audit.jsonl"
    log.write_text(_audit_line(_iso(NOW - 200 * DAY)) + "\n"
                   + _audit_line(_iso(NOW)) + "\n", encoding="utf-8")
    outbox = tmp_path / "outbox.jsonl"
    outbox.write_text(json.dumps({"ts": NOW - 200 * DAY, "kind": "alarm",
                                  "eventid": "old"}) + "\n",
                      encoding="utf-8")
    db = tmp_path / "watch.db"
    conn = sqlite3.connect(db)
    conn.executescript(watch.SCHEMA)
    conn.execute("INSERT INTO sweeps (ts, active_count) VALUES (?, 0)",
                 (NOW - 200 * DAY,))
    conn.commit()
    conn.close()

    rc = retention.main(["--audit", str(log), "--outbox", str(outbox),
                         "--db", str(db), "--days", "90", "--now", str(NOW)])

    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["audit"]["dropped"] == 1
    assert report["outbox"]["dropped"] == 1
    assert report["db"]["sweeps_dropped"] == 1
    assert len([x for x in log.read_text(encoding="utf-8").splitlines()
                if '"retention_prune"' not in x]) == 1


# --- Regression probes (independent P9 verification, commit 021f5fd) ---


def test_corte_estricto_observaciones_y_activas_jamas(tmp_path):
    """R1/S2 · req1+req3: ts==cutoff is kept (strict <); active never deleted."""
    cut = NOW - 90 * DAY
    db = tmp_path / "watch.db"
    conn = sqlite3.connect(db)
    conn.executescript(watch.SCHEMA)
    for eid, status, ls in [("acut", "active", cut), ("icut", "inactive", cut),
                            ("icut1", "inactive", cut - 1),
                            ("a400", "active", NOW - 400 * DAY),
                            ("aepoch", "active", 0.0)]:
        conn.execute("INSERT INTO observations (eventid, host, severity, first_seen,"
                     " last_seen, status) VALUES (?, 'h', 'High', ?, ?, ?)",
                     (eid, ls, ls, status))
    conn.commit()
    conn.close()
    r = retention.prune_db(db, max_age_days=90, now=NOW)
    conn = sqlite3.connect(db)
    left = {row[0] for row in conn.execute("SELECT eventid FROM observations")}
    conn.close()
    assert r == {"sweeps_dropped": 0, "observations_dropped": 1,
                 "skipped_symlinks": []}
    assert left == {"acut", "icut", "a400", "aepoch"}


def test_regla_dura_payoff_no_realarma_como_nuevo(tmp_path):
    """S6a · req3: the 400d active row survives and prevents the NEW re-alarm."""
    class Fake:
        def __init__(self, payload):
            self.payload = payload

        def call_tool(self, name, args=None):
            return self.payload

    p = {"eventid": "e1", "host": "h1", "severity": "High"}
    db = tmp_path / "watch.db"
    watch.sweep(Fake([p]), db, now=NOW - 400 * DAY)
    r = retention.prune_db(db, max_age_days=90, now=NOW)
    assert r["observations_dropped"] == 0
    r1 = watch.sweep(Fake([p]), db, now=NOW)
    assert r1["new"] == [] and [x["eventid"] for x in r1["recurrent"]] == ["e1"]


def test_rotados_de_log_con_nombre_custom_se_gestionan(tmp_path):
    """S5h · req2: --audit with another name applies age and cap to its rotated files too."""
    log = tmp_path / "custom.jsonl"
    log.write_text(_audit_line(_iso(NOW)) + "\n", encoding="utf-8")
    (tmp_path / "custom.jsonl.20260101T000000Z").write_text(
        _audit_line(_iso(NOW - 200 * DAY)) + "\n", encoding="utf-8")
    (tmp_path / "custom.jsonl.20260102T000000Z").write_text(
        _audit_line(_iso(NOW)) + "\n", encoding="utf-8")
    retention.prune_audit(log, max_age_days=90, max_bytes=10, keep_rotated=1,
                          now=NOW)
    en_disco = "".join(p.read_text(encoding="utf-8")
                       for p in tmp_path.glob("custom.jsonl*"))
    rotados = [p for p in tmp_path.glob("custom.jsonl.*")
               if p.suffix != ".lock"]
    assert _iso(NOW - 200 * DAY) not in en_disco, \
        "the expired line in the rotated file must be pruned"
    assert len(rotados) <= 1, \
        "the --keep cap must also apply to the custom-named log"


def test_reporte_lo_conservado_igual_a_lo_que_queda_tras_desborde(tmp_path):
    """S3b/R5 · req6: after cap overflow the report reconciles with the final state."""
    for i in range(3):
        (tmp_path / f"audit.jsonl.2026010{i + 1}T000000Z").write_text(
            _audit_line(_iso(NOW)) + "\n", encoding="utf-8")
    log = tmp_path / "audit.jsonl"
    log.write_text(_audit_line(_iso(NOW)) + "\n", encoding="utf-8")
    before = sum(len(p.read_text(encoding="utf-8").splitlines())
                 for p in tmp_path.glob("audit.jsonl*")
                 if p.suffix != ".lock")
    r = retention.prune_audit(log, max_age_days=90, max_bytes=10,
                              keep_rotated=2, now=NOW)
    after = sum(len([x for x in p.read_text(encoding="utf-8").splitlines()
                     if '"retention_prune"' not in x])
                for p in tmp_path.glob("audit.jsonl*")
                if p.suffix != ".lock")
    assert r["kept"] + r["dropped"] == before
    assert r["kept"] == after, "what was kept must be what remains on disk"


def test_lineas_con_ts_irrecuperable_se_conservan(tmp_path):
    """S1 · req4: garbage, null ts, missing ts, numeric ts and ISO are not deleted."""
    log = tmp_path / "audit.jsonl"
    log.write_text("this is not json\n"
                   + json.dumps({"ts": None, "action": "a"}) + "\n"
                   + json.dumps({"action": "b"}) + "\n"
                   + json.dumps({"ts": 12345, "action": "c"}) + "\n"
                   + _audit_line(_iso(NOW - 200 * DAY)) + "\n", encoding="utf-8")
    r = retention.prune_audit(log, max_age_days=90, now=NOW)
    txt = log.read_text(encoding="utf-8")
    assert r == {"kept": 4, "dropped": 1, "rotated": None, "files_removed": 0,
                 "skipped_symlinks": []}
    assert all(t in txt for t in ("this is not json", '"a"', '"b"', '"c"'))
    out = tmp_path / "outbox.jsonl"
    out.write_text(json.dumps({"ts": _iso(NOW - 200 * DAY),
                               "eventid": "iso"}) + "\n" + "garbage\n",
                   encoding="utf-8")
    r2 = retention.prune_outbox(out, max_age_days=30, now=NOW)
    assert r2["kept"] == 2 and r2["dropped"] == 0


def test_cooldown_podado_vuelve_a_alarma_y_fresco_calla(tmp_path):
    """R2 · interaction: pruning cooldown frees the notice; the fresh one stays silent."""
    from l2agent import notify
    out = tmp_path / "outbox.jsonl"
    out.write_text("", encoding="utf-8")
    (tmp_path / "outbox.jsonl.cooldown.json").write_text(
        json.dumps({"old": NOW - 200 * DAY, "recent": NOW - 0.5 * DAY}),
        encoding="utf-8")
    r = retention.prune_outbox(out, max_age_days=30, now=NOW)
    assert r["cooldown_dropped"] == 1
    dec = notify.decide(
        {"new": [{"eventid": "old", "host": "h", "severity": "High"},
                 {"eventid": "recent", "host": "h", "severity": "High"}]},
        outbox_path=out, now=NOW)
    assert [a["eventid"] for a in dec["alarms"]] == ["old"]
    assert [p["kind"] for p in dec["digest"]] == ["cooldown"]


def test_archivos_ausentes_y_no_op_no_escriben_nada(tmp_path):
    """S4a/S4b · invariants: with no files nothing is created; with no expired nothing changes."""
    import hashlib
    rc = retention.main(["--audit", str(tmp_path / "no.jsonl"),
                         "--outbox", str(tmp_path / "no-out.jsonl"),
                         "--db", str(tmp_path / "no.db"), "--now", str(NOW)])
    assert rc == 0 and list(tmp_path.iterdir()) == []
    log = tmp_path / "audit.jsonl"
    log.write_text(_audit_line(_iso(NOW)) + "\n", encoding="utf-8")
    h = hashlib.sha256(log.read_bytes()).hexdigest()
    r2 = retention.prune_audit(log, max_age_days=90, now=NOW)
    assert r2["dropped"] == 0
    assert hashlib.sha256(log.read_bytes()).hexdigest() == h


def test_main_rechaza_valores_negativos(tmp_path, capsys):
    """Advisory S7: a negative --days cannot wipe the whole history."""
    import pytest
    log = tmp_path / "audit.jsonl"
    log.write_text(_audit_line(_iso(NOW)) + "\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        retention.main(["--audit", str(log), "--days", "-1",
                        "--now", str(NOW)])
    assert len([x for x in log.read_text(encoding="utf-8").splitlines()
                if '"retention_prune"' not in x]) == 1


# --- Symlinks are never followed (finding C1) ---


def test_symlink_rotado_no_se_sigue_y_se_reporta(tmp_path):
    """C1 · a symlink rotated file is not read, rewritten or deleted.

    Its target lives outside the managed scope: it must stay intact and the
    symlink must be reported in skipped_symlinks instead of followed.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.jsonl"
    victim.write_text(_audit_line(_iso(NOW - 200 * DAY)) + "\n",
                      encoding="utf-8")
    log = tmp_path / "audit.jsonl"
    log.write_text(_audit_line(_iso(NOW)) + "\n", encoding="utf-8")
    link = tmp_path / "audit.jsonl.20260101T000000Z"
    link.symlink_to(victim)
    victim_bytes = victim.read_bytes()
    gestionados = [p for p in tmp_path.glob("audit.jsonl*")
                   if not p.is_symlink()]
    antes = sum(len(p.read_text(encoding="utf-8").splitlines())
                for p in gestionados)

    r = retention.prune_audit(log, max_age_days=90, now=NOW, keep_rotated=999)

    assert victim.read_bytes() == victim_bytes, \
        "the external target must stay intact"
    assert link.is_symlink(), \
        "the symlink is reported, not followed or deleted"
    assert r["skipped_symlinks"] == [link.name]
    assert r["files_removed"] == 0
    despues = sum(len(p.read_text(encoding="utf-8").splitlines())
                  for p in gestionados)
    assert r["kept"] + r["dropped"] == antes
    assert r["kept"] == despues, \
        "kept reconciles only over managed files"


def test_symlink_del_log_vivo_no_se_sigue(tmp_path):
    """C1 · symlinked audit.jsonl is not pruned or rotated through its target."""
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.jsonl"
    victim.write_text(_audit_line(_iso(NOW - 200 * DAY)) + "\n",
                      encoding="utf-8")
    log = tmp_path / "audit.jsonl"
    log.symlink_to(victim)
    victim_bytes = victim.read_bytes()

    r = retention.prune_audit(log, max_age_days=90, max_bytes=10, now=NOW)

    assert victim.read_bytes() == victim_bytes
    assert log.is_symlink(), "neither pruned, nor rotated, nor deleted"
    assert r == {"kept": 0, "dropped": 0, "rotated": None,
                 "files_removed": 0, "skipped_symlinks": [log.name]}


def test_symlink_outbox_y_cooldown_no_se_siguen(tmp_path):
    """C1 · symlinked outbox.jsonl and its .cooldown.json are not rewritten."""
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "outbox.jsonl"
    victim.write_text(json.dumps({"ts": NOW - 200 * DAY, "kind": "alarm",
                                  "eventid": "old"}) + "\n",
                      encoding="utf-8")
    cvictim = outside / "cooldown.json"
    cvictim.write_text(json.dumps({"old": NOW - 200 * DAY}),
                       encoding="utf-8")
    out = tmp_path / "outbox.jsonl"
    out.symlink_to(victim)
    clink = tmp_path / "outbox.jsonl.cooldown.json"
    clink.symlink_to(cvictim)
    victim_bytes, cvictim_bytes = victim.read_bytes(), cvictim.read_bytes()

    r = retention.prune_outbox(out, max_age_days=30, now=NOW)

    assert victim.read_bytes() == victim_bytes
    assert cvictim.read_bytes() == cvictim_bytes
    assert out.is_symlink() and clink.is_symlink()
    assert r == {"kept": 0, "dropped": 0, "cooldown_dropped": 0, "overflow_dropped": 0,
                 "skipped_symlinks": ["outbox.jsonl",
                                      "outbox.jsonl.cooldown.json"]}


def test_symlink_en_tope_no_se_borra_ni_ocupa_slot(tmp_path):
    """C1 · the --keep cap manages real files only; the symlink survives."""
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.jsonl"
    victim.write_text(_audit_line(_iso(NOW)) + "\n", encoding="utf-8")
    for i in (2, 3):
        (tmp_path / f"audit.jsonl.2026010{i}T000000Z").write_text(
            _audit_line(_iso(NOW)) + "\n", encoding="utf-8")
    log = tmp_path / "audit.jsonl"
    log.write_text(_audit_line(_iso(NOW)) + "\n", encoding="utf-8")
    link = tmp_path / "audit.jsonl.20260101T000000Z"
    link.symlink_to(victim)
    victim_bytes = victim.read_bytes()
    gestionados = [p for p in tmp_path.glob("audit.jsonl*")
                   if not p.is_symlink()]
    antes = sum(len(p.read_text(encoding="utf-8").splitlines())
                for p in gestionados)

    r = retention.prune_audit(log, max_age_days=90, keep_rotated=1, now=NOW)

    assert victim.read_bytes() == victim_bytes
    assert link.is_symlink()
    assert r["skipped_symlinks"] == [link.name]
    assert r["files_removed"] == 1  # only the oldest real one, never the symlink
    assert sorted(p.name for p in tmp_path.glob("audit.jsonl.2*")
                  if not p.is_symlink()) == ["audit.jsonl.20260103T000000Z"]
    despues = sum(len([x for x in p.read_text(encoding="utf-8").splitlines()
                       if '"retention_prune"' not in x])
                  for p in tmp_path.glob("audit.jsonl*")
                  if not p.is_symlink() and p.suffix != ".lock")
    assert r["kept"] + r["dropped"] == antes
    assert r["kept"] == despues


def test_symlink_vacio_no_se_elimina_en_limpieza(tmp_path):
    """C1 · empty-rotated cleanup neither deletes nor follows a symlink."""
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.jsonl"
    victim.write_text("", encoding="utf-8")
    log = tmp_path / "audit.jsonl"
    log.write_text(_audit_line(_iso(NOW)) + "\n", encoding="utf-8")
    link = tmp_path / "audit.jsonl.20260101T000000Z"
    link.symlink_to(victim)

    r = retention.prune_audit(log, max_age_days=90, now=NOW, keep_rotated=999)

    assert link.is_symlink(), \
        "the empty symlink is not deleted: it is reported, not followed"
    assert victim.exists()
    assert r["skipped_symlinks"] == [link.name]
    assert r["files_removed"] == 0


def test_db_symlink_no_se_abre_y_se_reporta(tmp_path):
    """C1 · symlinked watch.db is never opened: DELETE/VACUUM would hit the target."""
    outside = tmp_path / "outside"
    outside.mkdir()
    real = outside / "real.db"
    conn = sqlite3.connect(real)
    conn.executescript(watch.SCHEMA)
    conn.execute("INSERT INTO sweeps (ts, active_count) VALUES (?, 1)",
                 (NOW - 400 * DAY,))
    conn.commit()
    conn.close()
    real_bytes = real.read_bytes()
    link = tmp_path / "watch.db"
    link.symlink_to(real)

    r = retention.prune_db(link, max_age_days=90, now=NOW)

    assert real.read_bytes() == real_bytes, \
        "the external database must stay intact"
    assert link.is_symlink()
    assert r == {"sweeps_dropped": 0, "observations_dropped": 0,
                 "skipped_symlinks": [link.name]}


# --- Judgment Day round 1: C2/C3/C4/C6 (RED first) ---


def test_c2_lock_serializa_append_durante_poda(tmp_path):
    """C2: a cooperative writer BLOCKS while pruning holds the lock;
    the line is never lost."""
    import threading
    import time as _time
    from l2agent.audit import file_lock, log_decision
    log = tmp_path / "audit.jsonl"
    log_decision(log, actor="a", action="x", channel="lab", result="ok")
    started = threading.Event()
    done = threading.Event()

    def writer():
        started.set()
        log_decision(log, actor="b", action="y", channel="lab", result="ok")
        done.set()

    with file_lock(log):
        t = threading.Thread(target=writer)
        t.start()
        started.wait(1)
        _time.sleep(0.3)
        assert not done.is_set(), "the writer entered during the lock (live race)"
    t.join(2)
    assert done.is_set()
    text = log.read_text(encoding="utf-8")
    assert '"y"' in text  # the writer's line survives


def test_c2_falla_a_media_escritura_no_trunca_el_archivo(tmp_path,
                                                         monkeypatch):
    """C2/S1: if the write fails halfway, the original file stays intact."""
    from l2agent.audit import log_decision
    import l2agent.retention as ret
    log = tmp_path / "audit.jsonl"
    for i in range(3):
        log_decision(log, actor="a", action=f"x{i}", channel="lab",
                     result="ok")
    before = log.read_text(encoding="utf-8")

    def boom(*a, **k):
        raise OSError("simulated ENOSPC")

    monkeypatch.setattr("os.replace", boom)
    with pytest.raises(OSError):
        ret.prune_audit(log, max_age_days=1, now=_future_days(10))
    assert log.read_text(encoding="utf-8") == before  # intact


def test_c3_poda_no_rompe_la_cadena_p25(tmp_path):
    """C3: after pruning a chained log, --verify is still green and
    retention leaves a record of its run."""
    from l2agent.audit import log_decision as ld, verify_audit
    log = tmp_path / "audit.jsonl"
    for i in range(4):
        ld(log, actor="a", action=f"x{i}", channel="lab", result="ok")
    report = retention.prune_audit(log, max_age_days=2, now=_future_days(4))
    assert report["dropped"] >= 1
    v = verify_audit(log)
    assert v["ok"] is True, f"chain broken after pruning: {v}"
    assert v["unsealed"] == 0
    records = [json.loads(x) for x in
               log.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert any(r.get("action") == "retention_prune" for r in records), \
        "retention must leave a record in the audit"


def test_c4_cap_conserva_los_mas_nuevos_en_colisiones(tmp_path):
    """C4: with -N collisions of the same stamp, the cap keeps the newest
    (numeric order, not lexicographic)."""
    log = tmp_path / "audit.jsonl"
    log.write_text('{"ts":"2099-01-01T00:00:00+00:00","a":1}\n',
                   encoding="utf-8")
    stamp = "20260101T000000Z"
    names = [f"audit.jsonl.{stamp}"] + \
            [f"audit.jsonl.{stamp}-{n}" for n in range(1, 12)]
    for name in names:
        (tmp_path / name).write_text(
            '{"ts":"2099-01-01T00:00:00+00:00","a":1}\n', encoding="utf-8")
    report = retention.prune_audit(log, keep_rotated=5)
    alive = {f.name for f in tmp_path.iterdir()
             if f.name.startswith("audit.jsonl.")}
    newest = {f"audit.jsonl.{stamp}-{n}" for n in range(7, 12)}
    assert newest <= alive, f"survived {sorted(alive)}"
    assert report["files_removed"] == 7


def test_c6_keep_cero_es_invalido(tmp_path):
    """C6: --keep 0 would destroy everything not expired; it is rejected."""
    from l2agent.audit import log_decision
    from l2agent.retention import main as ret_main
    log = tmp_path / "audit.jsonl"
    log_decision(log, actor="a", action="x", channel="lab", result="ok")
    with pytest.raises(ValueError):
        retention.prune_audit(log, keep_rotated=0)
    with pytest.raises(SystemExit):  # CLI parser.error
        ret_main(["--audit", str(log), "--keep", "0"])


def _future_days(d: float) -> float:
    import time as _t
    return _t.time() + d * 86400.0


def test_r1_constancia_incluso_cuando_rota_en_la_misma_corrida(tmp_path):
    """R1: if the run rotates AND prunes, the retention_prune record is still
    written (mass mutation never goes unrecorded)."""
    log = tmp_path / "audit.jsonl"
    old = _audit_line(_iso(NOW - 200 * DAY))
    fresh = _audit_line(_iso(NOW))
    log.write_text(old + "\n" + old + "\n" + fresh + "\n" + fresh + "\n",
                   encoding="utf-8")
    r = retention.prune_audit(log, max_age_days=90, max_bytes=10,
                              keep_rotated=1, now=NOW)
    assert r["dropped"] >= 1 and r["rotated"] is not None
    records = [json.loads(x) for x in
               log.read_text(encoding="utf-8").splitlines()
               if '"retention_prune"' in x]
    assert records, "missing record after rotating+pruning in the same run"
    assert records[0]["detail"]["rotated"] == r["rotated"]


# --- Suspicions (A-1/A-2/R2/R3/S2/S3/S4 + outbox cap) — durable tests
# --- probe-validated by the independent verification (2026-11-13) ---


def _chain(recs):
    from l2agent.audit import _entry_hash
    prev, out = "", []
    for r in recs:
        r["prev_hash"] = prev
        r["entry_hash"] = _entry_hash(r)
        prev = r["entry_hash"]
        out.append(json.dumps(r, ensure_ascii=False))
    return out


def _rec(i, ts):
    return {"ts": _iso(ts), "actor": "a", "action": f"x{i}", "channel": "lab",
            "result": "ok", "detail": {}}


def test_a1_cadena_intacta_si_se_poda_vencidas_al_inicio(tmp_path):
    """A-1: pruning expired lines from an INTACT chain works (legitimate
    re-anchor) and verify stays green; only prior tampering must block."""
    from l2agent.audit import verify_audit
    log = tmp_path / "audit.jsonl"
    log.write_text("\n".join(_chain([
        _rec(0, NOW - 200 * DAY), _rec(1, NOW - 150 * DAY),
        _rec(2, NOW), _rec(3, NOW)])) + "\n", encoding="utf-8")
    r = retention.prune_audit(log, max_age_days=90, now=NOW)
    assert r["dropped"] == 2 and r["kept"] == 2
    assert verify_audit(log)["ok"] is True


def test_a1_vencida_en_el_medio_de_cadena_intacta(tmp_path):
    """A-1: an expired line in the middle of an intact chain is also pruned."""
    from l2agent.audit import verify_audit
    log = tmp_path / "audit.jsonl"
    log.write_text("\n".join(_chain([
        _rec(0, NOW), _rec(1, NOW - 200 * DAY), _rec(2, NOW)])) + "\n",
        encoding="utf-8")
    r = retention.prune_audit(log, max_age_days=90, now=NOW)
    assert r["dropped"] == 1 and r["kept"] == 2
    assert verify_audit(log)["ok"] is True


def test_a1_tamper_rechazado_y_archivo_intacto(tmp_path):
    """A-1: tampered content -> refused, file byte-identical, and the
    tampering remains detectable."""
    import hashlib
    from l2agent.audit import verify_audit
    log = tmp_path / "audit.jsonl"
    objs = [json.loads(x) for x in _chain([
        _rec(0, NOW - 200 * DAY), _rec(1, NOW - 150 * DAY),
        _rec(2, NOW), _rec(3, NOW)])]
    objs[2]["result"] = "denied"
    log.write_text("\n".join(json.dumps(o, ensure_ascii=False)
                             for o in objs) + "\n", encoding="utf-8")
    h = hashlib.sha256(log.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="tampered content"):
        retention.prune_audit(log, max_age_days=90, now=NOW)
    assert hashlib.sha256(log.read_bytes()).hexdigest() == h
    assert verify_audit(log)["ok"] is False


def test_a1_borrado_intermedio_rechazado(tmp_path):
    """A-1: deleting an intermediate line -> refused (missing link) and
    nothing is re-hashed."""
    import hashlib
    from l2agent.audit import verify_audit
    log = tmp_path / "audit.jsonl"
    objs = [json.loads(x) for x in _chain([
        _rec(0, NOW - 200 * DAY), _rec(1, NOW), _rec(2, NOW)])]
    del objs[1]
    log.write_text("\n".join(json.dumps(o, ensure_ascii=False)
                             for o in objs) + "\n", encoding="utf-8")
    h = hashlib.sha256(log.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="missing link"):
        retention.prune_audit(log, max_age_days=90, now=NOW)
    assert hashlib.sha256(log.read_bytes()).hexdigest() == h
    assert verify_audit(log)["ok"] is False


def test_a2_blanco_no_reinicia_ancla_con_podas_reales(tmp_path):
    """A-2: blank line between sealed lines + expired line at the end:
    no false positive and the blank survives."""
    from l2agent.audit import log_decision as ld, verify_audit
    log = tmp_path / "audit.jsonl"
    ld(log, actor="a", action="x", channel="lab", result="ok")
    with log.open("a", encoding="utf-8") as fh:
        fh.write("\n")
    ld(log, actor="a", action="y", channel="lab", result="ok")
    with log.open("a", encoding="utf-8") as fh:
        fh.write(_audit_line(_iso(NOW - 200 * DAY)) + "\n")
    r = retention.prune_audit(log, max_age_days=90, now=NOW)
    assert r["dropped"] == 1
    assert verify_audit(log)["ok"] is True
    assert "\n\n" in log.read_text(encoding="utf-8")


def test_r2_sidecar_lock_no_sigue_symlinks(tmp_path):
    """R2: a symlink planted at <log>.lock must not create files outside."""
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.txt"
    log = tmp_path / "audit.jsonl"
    log.write_text(_audit_line(_iso(NOW)) + "\n", encoding="utf-8")
    (tmp_path / "audit.jsonl.lock").symlink_to(victim)
    with pytest.raises(OSError):
        retention.prune_audit(log, max_age_days=90, now=NOW)
    assert not victim.exists(), "must not write through the sidecar"


def test_r3_constancia_sin_nombre_de_segmento_destruido(tmp_path):
    """R3: cap destroys the freshly rotated file (non-monotonic stamps) ->
    the record does not name it as live: rotated=null, it goes in cap_removed."""
    from datetime import datetime, timezone
    log = tmp_path / "audit.jsonl"
    old = _audit_line(_iso(NOW - 200 * DAY))
    fresh = _audit_line(_iso(NOW))
    log.write_text(old + "\n" + old + "\n" + fresh + "\n" + fresh + "\n",
                   encoding="utf-8")

    def stamp(days):
        return datetime.fromtimestamp(NOW + days * DAY,
                                      tz=timezone.utc
                                      ).strftime("%Y%m%dT%H%M%SZ")
    (tmp_path / f"audit.jsonl.{stamp(400)}").write_text(fresh + "\n",
                                                        encoding="utf-8")
    (tmp_path / f"audit.jsonl.{stamp(500)}").write_text(fresh + "\n",
                                                        encoding="utf-8")
    r = retention.prune_audit(log, max_age_days=90, max_bytes=10,
                              keep_rotated=1, now=NOW)
    records = [json.loads(x) for x in
               log.read_text(encoding="utf-8").splitlines()
               if '"retention_prune"' in x]
    assert records, "missing record"
    detail = records[0]["detail"]
    assert r["rotated"] and not (tmp_path / r["rotated"]).exists(), \
        "the scenario must destroy the freshly rotated file"
    assert detail["rotated"] is None
    assert r["rotated"] in detail["cap_removed"]


def test_s2_registros_u2028_u0085_u2029_byte_identicos(tmp_path):
    """S2: records with U+2028/U+0085/U+2029 survive pruning intact."""
    from l2agent.audit import log_decision as ld
    for i, payload in enumerate(("a\u2028b", "a\u0085b", "a\u2029b")):
        d = tmp_path / f"c{i}"
        d.mkdir()
        log = d / "audit.jsonl"
        first = ld(log, actor="a", action="v", channel="lab", result="ok",
                   detail={"q": payload})
        linea = (json.dumps(first, ensure_ascii=False) + "\n").encode("utf-8")
        with log.open("ab") as fh:
            fh.write(_audit_line(_iso(NOW - 200 * DAY)).encode("utf-8")
                     + b"\n")
        r = retention.prune_audit(log, max_age_days=90, now=NOW)
        assert r["dropped"] == 1
        assert log.read_bytes().split(b"\n")[0] + b"\n" == linea
        assert payload in log.read_text(encoding="utf-8")


def test_s3_negativos_en_biblioteca_y_cli(tmp_path):
    """S3: negative max_age_days is rejected in all 3 APIs and the CLI (exit 2),
    without mutating data."""
    from l2agent.retention import main as ret_main
    log = tmp_path / "audit.jsonl"
    log.write_text(_audit_line(_iso(NOW)) + "\n", encoding="utf-8")
    for fn in (lambda: retention.prune_audit(log, max_age_days=-1),
               lambda: retention.prune_outbox(tmp_path / "o.jsonl",
                                              max_age_days=-1),
               lambda: retention.prune_db(tmp_path / "w.db",
                                          max_age_days=-1)):
        with pytest.raises(ValueError, match="max_age_days must be >= 0"):
            fn()
    for flag in ("--days", "--outbox-days", "--db-days",
                 "--outbox-max-bytes"):
        with pytest.raises(SystemExit) as exc:
            ret_main(["--audit", str(log), flag, "-1"])
        assert exc.value.code == 2
    assert log.read_text(encoding="utf-8") == _audit_line(_iso(NOW)) + "\n"


def test_s4_rc_exacto_reporte_y_corrupto_intacto(tmp_path, capsys):
    """S4: corrupt artifact -> exact rc==1, complete report, others
    processed, corrupt one byte-identical."""
    log = tmp_path / "audit.jsonl"
    log.write_text(_audit_line(_iso(NOW - 200 * DAY)) + "\n",
                   encoding="utf-8")
    bad = tmp_path / "audit.jsonl.20260101T000000Z"
    bad.write_bytes(b"\xff\xfe garbage\n")
    outbox = tmp_path / "outbox.jsonl"
    outbox.write_text(json.dumps({"ts": NOW - 200 * DAY, "a": 1}) + "\n",
                      encoding="utf-8")
    rc = retention.main(["--audit", str(log), "--outbox", str(outbox),
                         "--db", str(tmp_path / "does-not-exist.db"),
                         "--now", str(NOW)])
    assert rc == 1
    report = json.loads(capsys.readouterr().out)
    assert report["audit"]["error"].startswith("UnicodeDecodeError")
    assert report["outbox"]["dropped"] == 1
    assert "error" not in report["db"]
    assert bad.read_bytes() == b"\xff\xfe garbage\n"


def test_cap_outbox_limites_exactos_y_cli(tmp_path, capsys):
    """Cap: exact size does not trim; --outbox-max-bytes bounds by dropping
    the oldest and reports it in overflow_dropped."""
    from l2agent.retention import main as ret_main
    out = tmp_path / "outbox.jsonl"
    linea = json.dumps({"ts": NOW, "id": -1, "pad": "x" * 60}) + "\n"
    out.write_text(linea, encoding="utf-8")
    r = retention.prune_outbox(out, max_age_days=90, now=NOW,
                               max_bytes=out.stat().st_size)
    assert r["overflow_dropped"] == 0
    assert out.read_text(encoding="utf-8") == linea
    with out.open("a", encoding="utf-8") as fh:
        for i in range(50):
            fh.write(json.dumps({"ts": NOW, "id": i,
                                 "pad": "x" * 100}) + "\n")
    rc = ret_main(["--audit", str(tmp_path / "no.jsonl"), "--outbox", str(out),
                   "--db", str(tmp_path / "no.db"),
                   "--outbox-max-bytes", "1000", "--now", str(NOW)])
    report = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert report["outbox"]["overflow_dropped"] > 0
    assert out.stat().st_size <= 1000



# --- Pre-existing A2/A4 (user authorization, 2026-11-13) ---


def test_a2_cap_cuenta_destruidos_con_u2028(tmp_path):
    """A2: line counting of a file destroyed by the cap splits only on
    \n (a record with U+2028 counts 1, not 2)."""
    from l2agent.audit import log_decision as ld, split_record_lines
    log = tmp_path / "audit.jsonl"
    ld(log, actor="a", action="x", channel="lab", result="ok",
       detail={"q": "a\u2028b"})  # the live one: record with U+2028 (1 line)
    # a rotated file with U+2028 that the cap will DESTROY + two ordinary rotated
    (tmp_path / "audit.jsonl.20260101T000000Z").write_text(
        '{"ts": "2026-11-13T00:00:00+00:00", "q": "a\u2028b"}\n',
        encoding="utf-8")
    for d in ("20260102", "20260103"):
        (tmp_path / f"audit.jsonl.{d}T000000Z").write_text(
            _audit_line(_iso(NOW)) + "\n", encoding="utf-8")
    r = retention.prune_audit(log, max_age_days=90, keep_rotated=1, now=NOW)
    assert r["files_removed"] == 2  # destroys 20260101 (U+2028) and 20260102
    # if the destroyed U+2028 file counted 2 lines: kept=1, dropped=3
    assert r["kept"] == 2 and r["dropped"] == 2


def test_a4_linea_oversized_no_vacia_la_cola(tmp_path):
    """A4: a single line larger than the cap is kept — the queue is never
    emptied; losing the newest is worse than overflowing."""
    log = tmp_path / "outbox.jsonl"
    huge = json.dumps({"ts": NOW, "id": 0, "pad": "x" * 5000}) + "\n"
    log.write_text(huge, encoding="utf-8")
    r = retention.prune_outbox(log, max_age_days=90, now=NOW, max_bytes=100)
    assert r["overflow_dropped"] == 0
    assert log.read_text(encoding="utf-8") == huge
