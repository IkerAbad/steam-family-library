"""Sesión por QR: espera de la aprobación y lectura del SteamID."""
import base64
import json

import steam_families as sf


def _jwt(sub="76561198000000000"):
    def b(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{b({'alg': 'none'})}.{b({'sub': sub})}.{'x' * 43}"


def test_steamid_sin_validar():
    assert sf.steamid_del_token_sin_validar(_jwt()) == "76561198000000000"


def test_espera_devuelve_el_token_al_aprobar(monkeypatch):
    respuestas = iter([{}, OSError("corte"), {"access_token": "tok"}])

    def falso(servicio, campos):
        r = next(respuestas)
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(sf, "api_post", falso)
    assert sf.qr_esperar("1", "r", espera=5, intervalo=0) == "tok"


def test_espera_caduca(monkeypatch):
    monkeypatch.setattr(sf, "api_post", lambda s, c: {})
    try:
        sf.qr_esperar("1", "r", espera=0.05, intervalo=0.01)
    except OSError as e:
        assert "no se aprobó" in str(e)
    else:
        raise AssertionError("debía caducar")
