"""Sesión por QR: renovación del token a partir del token de refresco."""
import base64
import json
import time

import steam_families as sf


def _jwt(sub="76561198000000000", exp=None):
    def b(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{b({'alg': 'none'})}.{b({'sub': sub, 'exp': exp})}.{'x' * 43}"


def test_steamid_sin_validar():
    assert sf.steamid_del_token_sin_validar(_jwt()) == "76561198000000000"


def test_renueva_con_refresco(tmp_path, monkeypatch):
    monkeypatch.setattr(sf, "ruta_token", lambda: tmp_path / "token.bin")
    monkeypatch.setattr(sf, "_guardar_secreto",
                        lambda r, t: (r.write_text(t), True)[1])
    monkeypatch.setattr(sf, "_leer_secreto",
                        lambda r: r.read_text() if r and r.exists() else None)
    refresco = _jwt(exp=time.time() + 86400)
    nuevo = _jwt(exp=time.time() + 3600)
    sf.guardar_refresco(refresco)
    visto = {}

    def falso_post(servicio, campos):
        visto.update(servicio=servicio, campos=campos)
        return {"access_token": nuevo}

    monkeypatch.setattr(sf, "api_post", falso_post)
    assert sf.leer_token() == nuevo
    assert visto["servicio"] == "GenerateAccessTokenForApp"
    assert visto["campos"]["steamid"] == "76561198000000000"


def test_sin_refresco_no_hay_token(tmp_path, monkeypatch):
    monkeypatch.setattr(sf, "ruta_token", lambda: tmp_path / "token.bin")
    assert sf.leer_token() is None
