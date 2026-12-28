"""Backup + restore of agent state (P14).

State (audit.jsonl, watch.db, outbox+cooldown) contains plaintext client
data and had no backup. Follows the ops backup scheme
(`~/projects/ops/scripts/engram-backup.sh`): WAL-safe snapshot, age/openssl
encryption with passphrase from env, local staging with rotation, and
offsite upload via google-agent CLI. In lab offsite is simulated with
--dry-run/--output; the prod path is paved without pretending to be tested.
P14 verification: backup + restore tested end to end.
"""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "backup-estado.sh"


def _run(tmp_path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    import os
    full = {**os.environ, **(env or {})}
    full.setdefault("NOC_BACKUP_KEEP", "3")
    full.setdefault("NOC_BACKUP_DIR", str(tmp_path / "staging"))
    return subprocess.run(
        ["bash", str(SCRIPT), *args], capture_output=True, text=True,
        env=full, timeout=60)


def _mk_state(state: Path) -> dict[str, str]:
    """Realistic lab state: audit + outbox JSONL, cooldown and watch.db."""
    state.mkdir(parents=True, exist_ok=True)
    (state / "audit.jsonl").write_text(
        '{"ts": "2026-11-09T00:00:00+00:00", "actor": "ana", '
        '"action": "route", "channel": "lab", "result": "L0", "detail": {}}\n',
        encoding="utf-8")
    (state / "outbox.jsonl").write_text(
        '{"ts": 1762000000.0, "kind": "alarm", "eventid": "e1"}\n',
        encoding="utf-8")
    (state / "outbox.jsonl.cooldown.json").write_text('{"e1": 1762000000.0}',
                                                     encoding="utf-8")
    conn = sqlite3.connect(state / "watch.db")
    conn.executescript(
        "CREATE TABLE observations (eventid TEXT PRIMARY KEY,"
        " host TEXT, status TEXT);"
        "INSERT INTO observations VALUES ('e1', 'server-sim-03', 'active');")
    conn.commit()
    conn.close()
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in state.iterdir() if p.name != "watch.db"}


def _db_rows(state: Path) -> list[tuple]:
    conn = sqlite3.connect(state / "watch.db")
    rows = conn.execute("SELECT * FROM observations").fetchall()
    conn.close()
    return rows


def test_backup_y_restore_de_punta_a_punta(tmp_path):
    state = tmp_path / "state"
    hashes = _mk_state(state)
    staging = tmp_path / "staging"
    salida = tmp_path / "simulated-offsite"

    r = _run(tmp_path, "--state-dir", str(state), "--dry-run",
             "--output", str(salida), "--keep", "3")
    assert r.returncode == 0, r.stderr
    artefactos = list(salida.iterdir())
    assert len(artefactos) == 1 and artefactos[0].name.startswith(
        "noc-agent-estado-")
    assert artefactos[0].name.endswith(".tar.gz")  # no passphrase: plain

    # disaster: state is lost
    for p in list(state.iterdir()):
        p.unlink()
    r = _run(tmp_path, "--restore", str(artefactos[0]), "--state-dir", str(state))
    assert r.returncode == 0, r.stderr
    for nombre, esperado in hashes.items():
        assert hashlib.sha256(
            (state / nombre).read_bytes()).hexdigest() == esperado
    assert _db_rows(state) == [("e1", "server-sim-03", "active")]


def test_restore_se_niega_a_pisar_sin_force(tmp_path):
    state = tmp_path / "state"
    _mk_state(state)
    out = tmp_path / "output"
    _run(tmp_path, "--state-dir", str(state), "--dry-run", "--output", str(out))
    arch = list(out.iterdir())[0]
    (state / "audit.jsonl").write_text('{"ts": "later"}\n', encoding="utf-8")

    r = _run(tmp_path, "--restore", str(arch), "--state-dir", str(state))
    assert r.returncode != 0
    assert "force" in (r.stdout + r.stderr).lower()
    assert "later" in (state / "audit.jsonl").read_text(encoding="utf-8")

    r = _run(tmp_path, "--restore", str(arch), "--state-dir", str(state), "--force")
    assert r.returncode == 0, r.stderr
    assert "later" not in (state / "audit.jsonl").read_text(encoding="utf-8")


def test_rotacion_conserva_keep(tmp_path):
    state = tmp_path / "state"
    _mk_state(state)
    staging = tmp_path / "staging"
    env = {"NOC_BACKUP_DIR": str(staging)}
    for _ in range(3):
        r = _run(tmp_path, "--state-dir", str(state), "--dry-run", "--keep", "2",
                 env=env)
        assert r.returncode == 0, r.stderr
    assert len(list(staging.iterdir())) == 2


def test_restore_verifica_checksums_del_manifest(tmp_path):
    state = tmp_path / "state"
    _mk_state(state)
    out = tmp_path / "output"
    _run(tmp_path, "--state-dir", str(state), "--dry-run", "--output", str(out))
    arch = list(out.iterdir())[0]
    # tamper: replace the audit content inside the tar
    import tarfile
    import io
    data = tmp_path / "tamper.tar.gz"
    with tarfile.open(arch) as src, tarfile.open(data, "w:gz") as dst:
        for m in src.getmembers():
            payload = src.extractfile(m).read()
            if m.name.endswith("audit.jsonl"):
                payload = b'{"ts": "tampered"}\n'
            m.size = len(payload)
            dst.addfile(m, io.BytesIO(payload))
    for p in list(state.iterdir()):
        p.unlink()
    r = _run(tmp_path, "--restore", str(data), "--state-dir", str(state))
    assert r.returncode != 0
    assert "sha256" in (r.stdout + r.stderr).lower()


@pytest.mark.skipif(shutil.which("age") is None
                    or shutil.which("script") is None,
                    reason="requires age + script(1) for non-interactive encryption")
def test_cifrado_con_passphrase_roundtrip(tmp_path):
    state = tmp_path / "state"
    hashes = _mk_state(state)
    out = tmp_path / "output"
    env = {"NOC_BACKUP_PASSPHRASE": "test-pass"}
    r = _run(tmp_path, "--state-dir", str(state), "--dry-run", "--output", str(out),
             env=env)
    assert r.returncode == 0, r.stderr
    arch = list(out.iterdir())[0]
    assert arch.name.endswith(".age")
    # the encrypted artifact does not contain plaintext state
    assert b"server-sim-03" not in arch.read_bytes()

    for p in list(state.iterdir()):
        p.unlink()
    r = _run(tmp_path, "--restore", str(arch), "--state-dir", str(state), env=env)
    assert r.returncode == 0, r.stderr
    for nombre, esperado in hashes.items():
        assert hashlib.sha256(
            (state / nombre).read_bytes()).hexdigest() == esperado


def test_uploader_exige_cifrado(tmp_path):
    """The prod path (real offsite) does not accept plaintext state."""
    state = tmp_path / "state"
    _mk_state(state)
    r = _run(tmp_path, "--state-dir", str(state))  # no --dry-run, no passphrase
    assert r.returncode != 0
    assert "encrypt" in (r.stdout + r.stderr).lower()
