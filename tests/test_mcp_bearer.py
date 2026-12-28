"""Hub bearer: resolution chain without ever printing it (P13).

Priority: explicit > MCP_BEARER env > file (MCP_BEARER_FILE env or the lab
default /tmp/.mcp_bearer). In production the file lives in $XDG_RUNTIME_DIR
or the service home, with 600 — see runbook §4.
"""

from __future__ import annotations

from agent import mcp_client


def test_bearer_file_env_apunta_a_otra_ubicacion(tmp_path, monkeypatch):
    """P13: production can live outside /tmp via MCP_BEARER_FILE."""
    bear = tmp_path / "runtime" / "mcp_bearer"
    bear.parent.mkdir()
    bear.write_text("prod-secret\n", encoding="utf-8")
    monkeypatch.delenv("MCP_BEARER", raising=False)
    monkeypatch.setenv("MCP_BEARER_FILE", str(bear))
    assert mcp_client.resolve_bearer() == "prod-secret"


def test_default_de_lab_sigue_siendo_tmp(tmp_path, monkeypatch):
    monkeypatch.delenv("MCP_BEARER", raising=False)
    monkeypatch.delenv("MCP_BEARER_FILE", raising=False)
    bear = tmp_path / "mcp_bearer"
    bear.write_text("lab-secret", encoding="utf-8")
    monkeypatch.setattr(mcp_client, "BEARER_FILE", bear)
    assert mcp_client.resolve_bearer() == "lab-secret"


def test_prioridad_explicito_env_archivo(tmp_path, monkeypatch):
    bear = tmp_path / "mcp_bearer"
    bear.write_text("from-file", encoding="utf-8")
    monkeypatch.setattr(mcp_client, "BEARER_FILE", bear)
    monkeypatch.setenv("MCP_BEARER", "from-env")
    assert mcp_client.resolve_bearer("explicit") == "explicit"
    assert mcp_client.resolve_bearer() == "from-env"
    monkeypatch.delenv("MCP_BEARER")
    monkeypatch.setenv("MCP_BEARER_FILE", str(bear))
    assert mcp_client.resolve_bearer() == "from-file"


def test_sin_bearer_nunca_falla_devuelve_vacio(monkeypatch, tmp_path):
    monkeypatch.delenv("MCP_BEARER", raising=False)
    monkeypatch.setenv("MCP_BEARER_FILE", str(tmp_path / "does-not-exist"))
    assert mcp_client.resolve_bearer() == ""


# --- JD#2 info rows: bearer permissions and diagnostics (A-1/B-3/B-4) ---


def test_archivo_con_permisos_abiertos_deja_aviso(tmp_path, capsys,
                                                  monkeypatch):
    """B-3: a bearer readable by other users is read, but leaves a persistent
    warning on stderr (before: total silence)."""
    from agent.mcp_client import resolve_bearer
    f = tmp_path / "bearer"
    f.write_text("secret123", encoding="utf-8")
    f.chmod(0o644)
    monkeypatch.setenv("MCP_BEARER_FILE", str(f))
    monkeypatch.delenv("MCP_BEARER", raising=False)
    assert resolve_bearer() == "secret123"
    assert "permissions" in capsys.readouterr().err


def test_path_configurado_ilegible_avisa(tmp_path, capsys, monkeypatch):
    """B-4: a configured MCP_BEARER_FILE that cannot be read warns instead
    of collapsing to '' without diagnostics (the late 401 misdiagnoses)."""
    from agent.mcp_client import resolve_bearer
    monkeypatch.setenv("MCP_BEARER_FILE", str(tmp_path / "does-not-exist"))
    monkeypatch.delenv("MCP_BEARER", raising=False)
    assert resolve_bearer() == ""
    assert "could not read" in capsys.readouterr().err


def test_bearer_600_no_avisa(tmp_path, capsys, monkeypatch):
    """B-3: only open permissions generate a warning (600 stays silent)."""
    from agent.mcp_client import resolve_bearer
    f = tmp_path / "bearer"
    f.write_text("secret123", encoding="utf-8")
    f.chmod(0o600)
    monkeypatch.setenv("MCP_BEARER_FILE", str(f))
    monkeypatch.delenv("MCP_BEARER", raising=False)
    assert resolve_bearer() == "secret123"
    assert capsys.readouterr().err == ""


def test_bearer_ilegible_devuelve_vacio_sin_excepcion(tmp_path, capsys,
                                                      monkeypatch):
    """B-4: chmod 000 never explodes: '' + warning."""
    from agent.mcp_client import resolve_bearer
    f = tmp_path / "bearer"
    f.write_text("x", encoding="utf-8")
    f.chmod(0o000)
    monkeypatch.setenv("MCP_BEARER_FILE", str(f))
    monkeypatch.delenv("MCP_BEARER", raising=False)
    assert resolve_bearer() == ""
    assert "could not read" in capsys.readouterr().err
