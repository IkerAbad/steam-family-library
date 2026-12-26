#!/usr/bin/env python3
"""
Steam Families: exporta tu biblioteca familiar y detecta lo que ha entrado.

Un solo archivo, sin dependencias. Hace tres cosas:

  python steam_families.py            abre la interfaz en el navegador
  python steam_families.py --exportar exporta sin interfaz (necesita token)
  python steam_families.py --panel    regenera el panel a partir del CSV

El token se lee de la sesión del cliente de Steam; si no está, se pega a mano.
Se guarda cifrado con DPAPI y la cookie no se guarda.
"""

import argparse
import base64
import csv
import ctypes
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zipfile
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


# =====================  exportador  =====================

API = "https://api.steampowered.com"
COMUNIDAD = "https://steamcommunity.com"
TIENDA = "https://store.steampowered.com"
VERSION = "3.3.0"
UA = f"steam-family-library/{VERSION}"
EXCLUDE_REASONS = {
    0: "",
    1: "excluido por el dueño",
    2: "no se puede compartir",
    3: "restringido por región o DRM",
}
COLUMNAS = [
    "appid", "name", "source", "playable", "exclude_reason",
    "playtime_minutes", "acquired", "last_played", "store_url",
]
DIAS_NOMBRES = 7


_IDIOMA = threading.local()


def idioma(valor=None):
    """Idioma de la petición en curso: «en» por defecto, «es» si la interfaz está en español."""
    if valor is not None:
        _IDIOMA.valor = "en" if str(valor).lower().startswith("en") else "es"
    return getattr(_IDIOMA, "valor", "en")


def tr(es, en):
    """Devuelve el texto en el idioma de la petición en curso."""
    return en if idioma() == "en" else es


_PROGRESO = {"activo": False, "texto": ""}
_PROGRESO_CANDADO = threading.Lock()


def progreso(texto):
    """Marca lo que está haciendo la exportación para que la página lo enseñe."""
    with _PROGRESO_CANDADO:
        _PROGRESO["texto"] = texto
        _PROGRESO["activo"] = True


def parar_progreso():
    with _PROGRESO_CANDADO:
        _PROGRESO["activo"] = False


def leer_progreso():
    with _PROGRESO_CANDADO:
        return dict(_PROGRESO)


def die(msg):
    raise SystemExit(msg)


def carpeta(texto):
    """Valida y prepara la carpeta de datos. Falla con un mensaje útil, no con un traceback."""
    raros = sorted({c for c in texto if c in '"<>|*?'}) if os.name == "nt" else []
    if raros:
        die(tr(f"la ruta {texto} lleva caracteres no válidos ({', '.join(raros)}). "
               "Suele ser una comilla colada por la barra final de la ruta.",
               f"the path {texto} has invalid characters ({', '.join(raros)}). "
               "It is usually a quote swallowed by the trailing slash of the path."))
    try:
        p = Path(texto).expanduser().resolve()
        if p.exists() and not p.is_dir():
            die(tr(f"{p} existe y no es una carpeta", f"{p} exists and it is not a folder"))
        p.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        die(tr(f"no puedo usar la carpeta {texto}: {e}", f"cannot use the folder {texto}: {e}"))
    return p


def api_get(metodo, params, intentos=3):
    """GET a la API de Steam. Reintenta solo lo que puede ser pasajero: 5xx y red."""
    url = f"{API}/{metodo}/?" + urllib.parse.urlencode(params, doseq=True)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    for intento in range(intentos):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                try:
                    return json.load(resp).get("response", {})
                except ValueError:
                    die(tr("Steam devolvió una respuesta ilegible (no es JSON).",
                           "Steam returned an unreadable response (not JSON)."))
        except urllib.error.HTTPError as e:
            if (e.code >= 500 or e.code == 429) and intento < intentos - 1:
                time.sleep(2 + 3 * intento)
                continue
            cuerpo = e.read().decode("utf-8", "replace")[:400]
            if e.code in (401, 403):
                # Si el token rechazado es el guardado, no tiene sentido reintentarlo
                # en cada apertura: se borra y la próxima vez se pide uno nuevo.
                guardado = _leer_secreto(ruta_token())
                if params.get("access_token") and params["access_token"] == guardado:
                    olvidar_token()
                pista = tr("\nSteam ha rechazado el token. Inicia sesión con el QR o vuelve a entrar en el cliente de Steam.",
                           "\nSteam rejected the token. Sign in with the QR code or sign in again in the Steam client.")
            else:
                pista = ""
            die(tr(f"{metodo} devolvió HTTP {e.code}\n{cuerpo}{pista}",
                   f"{metodo} returned HTTP {e.code}\n{cuerpo}{pista}"))
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if intento < intentos - 1:
                time.sleep(2 + 3 * intento)
                continue
            motivo = getattr(e, "reason", e)
            die(tr(f"no se pudo conectar con la API de Steam: {motivo}",
                   f"could not connect to the Steam API: {motivo}"))


def normaliza_token(texto):
    """Acepta el JWT, la cookie steamLoginSecure entera o el JSON antiguo del endpoint."""
    t = (texto or "").strip().strip("\"'")
    if t.startswith("{"):
        try:
            datos = json.loads(t)
            interno = (datos.get("data") or {}).get("webapi_token") or datos.get("webapi_token")
            if interno:
                t = str(interno).strip().strip("\"'")
        except Exception:
            pass
    if "steamLoginSecure=" in t:
        t = t.split("steamLoginSecure=", 1)[1].split(";", 1)[0]
    if "||" in t:
        t = t.split("||", 1)[1]
    return t.strip()


def steamid_del_token(token):
    partes = token.split(".")
    if len(partes) != 3:
        die(tr("el token no parece un JWT. Copia el valor entero de la cookie steamLoginSecure",
               "that does not look like a JWT. Copy the whole steamLoginSecure cookie value"))
    if len(partes[2]) < 40:
        die(tr(f"el token está cortado: la firma tiene {len(partes[2])} caracteres y deberían ser 43. "
               "Cópialo entero, incluida la parte que va después de «||».",
               f"the token is truncated: the signature has {len(partes[2])} characters and should be 43. "
               "Copy it whole, including the part after “||”."))
    try:
        relleno = partes[1] + "=" * (-len(partes[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(relleno))
    except Exception:
        die(tr("no se pudo leer el contenido del token", "could not read the token contents"))
    exp = claims.get("exp")
    if exp and datetime.now(tz=timezone.utc).timestamp() > exp:
        die(tr("ese token ya ha caducado. Inicia sesión de nuevo con el QR (--login-qr)",
               "that token has already expired. Sign in again with the QR code (--login-qr)"))
    sid = claims.get("sub")
    if not sid:
        die(tr("el token no lleva SteamID", "the token has no SteamID"))
    return str(sid)


def etiqueta(steamid):
    """Identificador estable sin exponer el SteamID: mismo número siempre, sin nombre."""
    return hashlib.sha256(steamid.encode()).hexdigest()[:10]


def nombres(steamids, previos=None, api_key="", aviso=None):
    """Alias público de cada miembro. Sin API key: endpoint de la comunidad.

    `previos` va por etiqueta (hash), no por SteamID, para no guardar los IDs.
    429 significa que Steam ha frenado las peticiones: se espera 20 s y se
    reintenta el mismo miembro, con tres esperas como máximo por ejecución.
    Si sigue frenando, lo que falte se deja para la siguiente.
    """
    previos = dict(previos or {})
    out = {}
    faltan = []
    for sid in steamids:
        h = etiqueta(sid)
        previo_nombre = previos.get(h, "")
        if previo_nombre and not previo_nombre.startswith("Miembro "):
            out[sid] = previo_nombre
        else:
            faltan.append(sid)
    if not faltan:
        return out

    if api_key:
        try:
            params = urllib.parse.urlencode({"key": api_key, "steamids": ",".join(faltan)})
            url = f"{API}/ISteamUser/GetPlayerSummaries/v2/?{params}"
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=20) as r:
                for p in json.load(r).get("response", {}).get("players", []):
                    sid = str(p.get("steamid", ""))
                    if sid in faltan and p.get("personaname"):
                        out[sid] = p["personaname"].strip()
        except Exception:
            pass

    pendientes = [s for s in faltan if s not in out]
    # Uno por uno: Steam devuelve 429 si se piden varios SteamID en la misma llamada.
    # Si aun así frena, se espera 20 s y se reintenta, con tres esperas como máximo
    # por ejecución: un minuto de margen y nunca deja la interfaz colgada.
    esperas = 0
    for i, sid in enumerate(pendientes):
        if not sid:
            continue
        if i:
            time.sleep(1.1)
        if aviso:
            aviso(tr(f"Nombres: {i + 1}/{len(pendientes)}…",
                     f"Names: {i + 1}/{len(pendientes)}…"))
        while True:
            try:
                url = COMUNIDAD + "/actions/ajaxresolveusers?steamids=" + sid
                req = urllib.request.Request(url, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=20) as r:
                    for u in json.load(r):
                        if str(u.get("steamid", "")) == sid and u.get("persona_name"):
                            out[sid] = u["persona_name"].strip()
                break
            except urllib.error.HTTPError as e:
                if e.code != 429:
                    break
                if esperas >= 3:
                    # Steam sigue frenando: lo que quede, para la próxima ejecución.
                    return out
                esperas += 1
                time.sleep(20)
            except Exception:
                break

    return out


def rellenar_huecos(alias, miembros, yo, otros=()):
    """Quien no se haya podido resolver sale como Miembro 1, 2... siempre el mismo."""
    n = 0
    orden = list(miembros) + [s for s in sorted(otros) if s not in miembros]
    for sid in orden:
        if sid == yo or sid in alias:
            continue
        n += 1
        alias[sid] = f"Miembro {n}"
    return alias


def dia(epoch):
    if not epoch:
        return ""
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d")


def nombres_caducados(fecha, dias=DIAS_NOMBRES):
    """True si la fecha (YYYY-MM-DD) no se puede leer o ya tiene `dias` o más."""
    try:
        cuando = datetime.strptime(str(fecha)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return True
    return (datetime.now().date() - cuando).days >= dias


def descargar(token, con_free, con_no_juegos, con_nombres=True, previo=None, api_key="", aviso=None):
    yo = steamid_del_token(token)

    fam = api_get("IFamilyGroupsService/GetFamilyGroupForUser/v1", {
        "access_token": token,
        "steamid": yo,
        "include_family_group_response": "true",
    })
    grupo_id = fam.get("family_groupid")
    if not grupo_id or fam.get("is_not_member_of_any_group"):
        die(tr("esta cuenta no está en ningún grupo familiar de Steam, así que no hay biblioteca compartida",
               "this account is not in a Steam family group, so there is no shared library"))

    grupo = fam.get("family_group", {})
    miembros = [str(m.get("steamid")) for m in grupo.get("members", [])]

    lib = api_get("IFamilyGroupsService/GetSharedLibraryApps/v1", {
        "access_token": token,
        "family_groupid": grupo_id,
        "include_own": "true",
        "include_excluded": "true",
        "include_free": str(bool(con_free)).lower(),
        "include_non_games": str(bool(con_no_juegos)).lower(),
        "language": "english" if idioma() == "en" else "spanish",
    })
    apps = lib.get("apps", [])
    if not apps:
        die(tr("la API no devolvió ninguna app. Puede que el token sea de otra cuenta",
               "the API returned no apps. The token may belong to another account"))

    todos = set(miembros)
    for a in apps:
        todos.update(str(o) for o in a.get("owner_steamids", []))
    cacheados = (previo or {}).get("nombres") or {}
    previos_nombres = cacheados
    alias = {}
    if con_nombres:
        # Con API key se refrescan siempre (una sola llamada); sin ella, cada semana.
        if api_key or nombres_caducados((previo or {}).get("nombres_fecha")):
            previos_nombres = {}
        alias = nombres([s for s in sorted(todos) if s != yo], previos_nombres, api_key, aviso)
        # Si el refresco falla, se conserva el último nombre bueno antes de numerar.
        for sid in todos:
            if sid not in alias and sid != yo:
                anterior = cacheados.get(etiqueta(sid), "")
                if anterior and not anterior.startswith("Miembro "):
                    alias[sid] = anterior
        alias = rellenar_huecos(alias, miembros, yo, todos)
    else:
        # Sin consultar: los nombres guardados se reutilizan para «quién».
        for sid in todos:
            nombre = previos_nombres.get(etiqueta(sid), "")
            if nombre and nombre != "tú":
                alias[sid] = nombre
    alias[yo] = "tú"

    juegos, csv_filas, snapshot = [], [], {}
    previos_juegos = (previo or {}).get("juegos") or {}
    hoy = datetime.now().strftime("%Y-%m-%d")
    for a in apps:
        appid = a.get("appid")
        duenos = [str(o) for o in a.get("owner_steamids", [])]
        motivo = a.get("exclude_reason", 0)
        nombre = a.get("name", "")
        propio = yo in duenos
        antes = previos_juegos.get(str(appid)) or {}
        juego = {
            "appid": appid,
            "name": nombre,
            "source": "own" if propio else "family",
            "playable": motivo == 0,
            "exclude_reason": EXCLUDE_REASONS.get(motivo, f"desconocido ({motivo})"),
            "playtime_minutes": a.get("rt_playtime", 0),
            "acquired": dia(a.get("rt_time_acquired")),
            "last_played": dia(a.get("rt_last_played")),
            "store_url": f"https://store.steampowered.com/app/{appid}",
            "owners": [etiqueta(o) for o in duenos],
        }
        juegos.append(juego)
        csv_filas.append({k: v for k, v in juego.items() if k in COLUMNAS})
        snapshot[str(appid)] = {
            "n": nombre,
            "o": sorted(juego["owners"]),
            "p": juego["playable"],
            # se conserva la fecha en la que lo vimos por primera vez
            "v": antes.get("v") or hoy,
        }

    juegos.sort(key=lambda g: g["name"].lower())
    csv_filas.sort(key=lambda g: g["name"].lower())

    return {
        "yo": etiqueta(yo),
        "grupo": {"id": grupo_id, "nombre": grupo.get("name", ""), "miembros": len(miembros)},
        "alias": {etiqueta(k): v for k, v in alias.items()},
        "juegos": juegos,
        "csv": csv_filas,
        "snapshot": {
            "fecha": datetime.now(tz=timezone.utc).isoformat(timespec="seconds"),
            "yo": etiqueta(yo),
            "grupo": grupo.get("name", ""),
            "nombres": ({etiqueta(k): v for k, v in alias.items()} if con_nombres
                        else (previo or {}).get("nombres", {})),
            "nombres_fecha": (datetime.now().strftime("%Y-%m-%d") if con_nombres
                              else (previo or {}).get("nombres_fecha", "")),
            "juegos": snapshot,
        },
    }


def es_gratis(appid):
    """True/False si la ficha de la tienda lo dice; None si no se puede saber."""
    try:
        url = (f"{TIENDA}/api/appdetails?appids={appid}"
               "&filters=basic&l=spanish")
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            datos = json.load(r)
        info = (datos.get(str(appid)) or {}).get("data") or {}
        if "is_free" in info:
            return bool(info["is_free"])
    except Exception:
        pass
    return None


def comparar(antes, despues, yo, alias):
    """Novedades entre dos retratos de la biblioteca."""
    previos = (antes or {}).get("juegos", {})
    actuales = despues.get("juegos", {})
    eventos = []

    def quien(ids):
        otros = [i for i in ids if i != yo]
        nombres = [alias.get(i, "") for i in otros]
        nombres = [n for n in nombres if n]
        return ", ".join(sorted(nombres)) if nombres else ""

    for appid, j in actuales.items():
        if appid not in previos:
            eventos.append({
                "evento": "nuevo",
                "appid": int(appid),
                "nombre": j["n"],
                "quien": quien(j["o"]),
                "propio": yo in j["o"],
            })
        else:
            nuevos = set(j["o"]) - set(previos[appid]["o"])
            if nuevos:
                eventos.append({
                    "evento": "nuevo_dueno",
                    "appid": int(appid),
                    "nombre": j["n"],
                    "quien": quien(nuevos),
                    "propio": yo in nuevos,
                })

    for appid, j in previos.items():
        if appid not in actuales:
            eventos.append({
                "evento": "fuera",
                "appid": int(appid),
                "nombre": j["n"],
                "quien": quien(j["o"]),
                "propio": yo in j["o"],
            })

    eventos.sort(key=lambda e: (e["evento"], e["nombre"].lower()))
    return eventos


def escribir_atomico(ruta, texto, encoding="utf-8"):
    """Escribe a un temporal y lo cambia de golpe: nunca deja el fichero a medias."""
    ruta = Path(ruta)
    temporal = ruta.with_name(ruta.name + ".tmp")
    try:
        temporal.write_text(texto, encoding=encoding)
        os.replace(temporal, ruta)
    finally:
        try:
            temporal.unlink()
        except OSError:
            pass


def escribir_csv(ruta, filas, campos=None):
    ruta = Path(ruta)
    temporal = ruta.with_name(ruta.name + ".tmp")
    try:
        with open(temporal, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=campos or COLUMNAS, extrasaction="ignore")
            w.writeheader()
            w.writerows(filas)
        os.replace(temporal, ruta)
    finally:
        try:
            temporal.unlink()
        except OSError:
            pass


def anotar_historial(ruta, eventos, ahora):
    """Añade novedades sin repetir el mismo evento del mismo día. Devuelve cuántas añade."""
    ruta = Path(ruta)
    filas = []
    claves = set()
    if ruta.exists() and ruta.stat().st_size:
        try:
            with ruta.open(encoding="utf-8-sig", newline="") as f:
                for fila in csv.DictReader(f):
                    filas.append(fila)
                    claves.add((str(fila.get("fecha", ""))[:10],
                                fila.get("evento", ""),
                                str(fila.get("appid", ""))))
        except (OSError, csv.Error, UnicodeDecodeError):
            try:
                ruta.replace(ruta.with_name("historial.corrupto.csv"))
            except OSError:
                pass
            filas, claves = [], set()

    dia = ahora[:10]
    nuevas = []
    for e in eventos:
        clave = (dia, e["evento"], str(e["appid"]))
        if clave in claves:
            continue
        claves.add(clave)
        nuevas.append(e)
    if not nuevas:
        return 0

    campos = ["fecha", "evento", "appid", "nombre", "quien", "propio"]
    temporal = ruta.with_name(ruta.name + ".tmp")
    try:
        with open(temporal, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=campos, extrasaction="ignore")
            w.writeheader()
            w.writerows(filas)
            for e in nuevas:
                w.writerow({"fecha": ahora, "evento": e["evento"], "appid": e["appid"],
                            "nombre": e["nombre"], "quien": e.get("quien", ""),
                            "propio": "si" if e["propio"] else "no"})
        os.replace(temporal, ruta)
    finally:
        try:
            temporal.unlink()
        except OSError:
            pass
    return len(nuevas)


def fecha_legible(texto):
    """'2026-11-22 10:00' -> '22/11/2026 10:00'. Si no encaja, se deja igual."""
    try:
        return datetime.strptime(str(texto), "%Y-%m-%d %H:%M").strftime("%d/%m/%Y %H:%M")
    except (TypeError, ValueError):
        return str(texto)


def chivato(eventos, ahora):
    def de(e):
        if e["quien"]:
            return e["quien"]
        return tr("ti", "you") if e["propio"] else tr("otro miembro", "another member")

    lineas = [tr(f"Novedades del {fecha_legible(ahora)}",
                 f"Changes from {fecha_legible(ahora)}"), ""]
    if not eventos:
        lineas.append(tr("Sin cambios desde la última vez.",
                         "No changes since the last run."))
    for e in eventos:
        extra = tr("  [gratis]", "  [free]") if e.get("gratis") else ""
        quien = de(e)
        if e["evento"] == "nuevo":
            lineas.append(tr(f"+ {e['nombre']}  (de {quien}){extra}",
                             f"+ {e['nombre']}  (from {quien}){extra}"))
        elif e["evento"] == "nuevo_dueno":
            lineas.append(tr(f"= {e['nombre']}  (ahora también de {quien})",
                             f"= {e['nombre']}  (now also from {quien})"))
        else:
            lineas.append(tr(f"- {e['nombre']}  (ya no está; era de {quien})",
                             f"- {e['nombre']}  (gone; it was from {quien})"))
    return "\n".join(lineas) + "\n"




# =====================  panel  =====================

def leer_json(ruta, defecto=None):
    try:
        return json.loads(Path(ruta).read_text(encoding="utf-8"))
    except Exception:
        return {} if defecto is None else defecto




PLANTILLA = r"""<!doctype html>
<html lang="__LANG__">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'><rect width='16' height='16' rx='3' fill='%2366c0f4'/><text x='8' y='12' font-size='10' font-family='sans-serif' text-anchor='middle' fill='%2312151a'>S</text></svg>">
<title>__TITULO__</title>
<script>try{const t=localStorage.getItem("sf-tema");document.documentElement.dataset.tema=(t==="claro"||t==="oscuro")?t:(matchMedia("(prefers-color-scheme: light)").matches?"claro":"oscuro");}catch(e){}</script>
<style>
:root { --fondo:#12151a; --panel:#1a1f26; --borde:#2a313b; --texto:#dfe6ee; --suave:#8b98a8; --acento:#66c0f4; --verde:#7bd88f; --ambar:#e0b341; --rojo:#e06c6c; }
* { box-sizing:border-box; }
body { margin:0; background:var(--fondo); color:var(--texto); font-family:"Segoe UI",system-ui,-apple-system,sans-serif; font-size:14px; }
header { padding:22px 24px 6px; display:flex; align-items:flex-start; gap:14px; }
header .titulo { flex:1 1 auto; min-width:0; }
h1 { font-size:20px; margin:0 0 6px; font-weight:600; }
#stats { margin:0; color:var(--suave); font-size:13px; }
#stats b { color:var(--texto); font-weight:600; }
.idiomas { display:flex; border:1px solid var(--borde); border-radius:6px; overflow:hidden; flex:0 0 auto; }
.idiomas button { background:var(--panel); color:var(--suave); border:0; padding:5px 9px; font:inherit; font-size:12px; line-height:1; cursor:pointer; }
.idiomas button:hover { color:var(--texto); }
.idiomas button[aria-pressed="true"] { background:#22303c; color:var(--acento); }
.aviso { margin:10px 24px 0; padding:9px 12px; border-radius:8px; background:#16241a; border:1px solid #2f5c3b; color:var(--verde); font-size:13px; }
.saltar { position:absolute; left:-9999px; top:0; }
.saltar:focus { left:12px; top:10px; z-index:10; background:var(--panel); color:var(--texto); border:1px solid var(--acento); border-radius:6px; padding:8px 12px; }
.aviso button { float:right; background:none; border:none; color:var(--verde); cursor:pointer; font:inherit; text-decoration:underline; }
.controles { display:flex; flex-wrap:wrap; gap:8px; padding:14px 24px 8px; align-items:center; }
input[type=search], select { background:var(--panel); color:var(--texto); border:1px solid var(--borde); border-radius:6px; padding:7px 10px; font:inherit; }
input[type=search] { flex:1 1 280px; min-width:220px; }
input[type=search]:focus, select:focus { outline:none; border-color:var(--acento); }
label.check { display:flex; align-items:center; gap:6px; color:var(--suave); font-size:13px; padding:0 4px; cursor:pointer; }
label.check input { accent-color:var(--acento); }
#resumen { padding:2px 24px 10px; color:var(--suave); font-size:13px; }
#elegido { padding:0 24px 10px; color:var(--acento); font-size:13px; min-height:18px; }
#elegido:empty { display:none; }
tbody tr.elegido td { background:#1b2a36; }
table { width:100%; min-width:900px; border-collapse:collapse; table-layout:fixed; }
thead th { position:sticky; top:0; background:var(--panel); text-align:left; padding:9px 12px; font-size:12px; text-transform:uppercase; letter-spacing:.04em; color:var(--suave); border-bottom:1px solid var(--borde); user-select:none; cursor:pointer; }
thead th[data-campo]:hover { color:var(--texto); }
thead th:focus { outline:1px solid var(--acento); outline-offset:-1px; }
.flecha { color:var(--acento); margin-left:5px; font-size:10px; }
body > table thead th:nth-child(2) { width:150px; }
body > table thead th:nth-child(3) { width:100px; }
body > table thead th:nth-child(4) { width:180px; }
body > table thead th:nth-child(5) { width:100px; }
body > table thead th:nth-child(6) { width:120px; }
body > table thead th:nth-child(7) { width:100px; }
thead th.der { text-align:right; }
tbody td { padding:8px 12px; border-bottom:1px solid #1e242c; vertical-align:middle; }
body.compacto tbody td { padding:3px 10px; font-size:12px; }
body.compacto thead th { padding:5px 10px; }
body.compacto #miembrosCaja td, body.compacto #miembrosCaja th,
body.compacto #topCaja td, body.compacto #topCaja th { padding:3px 8px; }
tbody td:first-child { overflow:hidden; }
tbody tr:hover { background:#171c23; }
td.der { text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }
.nombre { display:flex; align-items:center; gap:8px; min-width:0; }
.nombre a { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; color:var(--acento); text-decoration:none; }
.nombre a:hover { text-decoration:underline; }
.marca { font-size:11px; padding:1px 7px; border-radius:10px; border:1px solid; white-space:nowrap; }
.prestado { color:var(--verde); border-color:#2f5c3b; background:#16241a; }
.propio { color:var(--suave); border-color:#333b45; background:#1b2027; }
.bloqueado { color:var(--ambar); border-color:#5a4a22; background:#241f11; }
.nuevo { color:var(--acento); border-color:#2b5878; background:#14222c; }
.fuera { color:var(--rojo); border-color:#5c2f2f; background:#241717; }
.dim { color:var(--suave); }
.si { color:var(--verde); }
.no { color:var(--rojo); }
.icono { background:none; border:0; color:var(--suave); cursor:pointer; font:inherit; font-size:13px; line-height:1; padding:0 2px; }
.icono:hover { color:var(--acento); }
.icono[aria-pressed="true"] { color:var(--ambar); }
.icono.notaBoton.conNota { color:var(--ambar); }
tr.oculto { opacity:.55; }
.atajo { background:#22303c; color:var(--acento); border:1px solid #2b5878; border-radius:6px; padding:7px 12px; font:inherit; cursor:pointer; }
.atajo:hover { background:#2a3d4d; }
.sec { background:var(--panel); color:var(--suave); border:1px solid var(--borde); border-radius:6px; padding:7px 12px; font:inherit; cursor:pointer; }
.sec:hover { background:#1f252d; color:var(--texto); }
#vacio { padding:30px 24px; color:var(--suave); }
#version { padding:8px 24px 20px; color:#5d6773; font-size:11px; text-align:right; }
#ajustes { padding:8px 24px 0; display:flex; flex-wrap:wrap; justify-content:flex-end; align-items:center; gap:8px; }
#cadaCaja { font-size:13px; color:var(--suave); margin-right:10px; }
#cadaCaja select { margin-left:6px; }
#cadaEstado { font-size:12px; color:var(--suave); margin-right:8px; }
#historialCaja { padding:16px 24px 30px; border-top:1px solid var(--borde); }
#miembrosCaja { padding:16px 24px 0; border-top:1px solid var(--borde); }
#mesesCaja { padding:16px 24px 0; border-top:1px solid var(--borde); }
#fueraCaja { padding:16px 24px 0; border-top:1px solid var(--borde); }
#fueraCaja h2 { font-size:15px; margin:0 0 10px; font-weight:600; }
#fueraLista ul { margin:0; padding-left:18px; color:var(--suave); font-size:13px; }
#fueraLista li { margin:4px 0; }
#mesesCaja h2 { font-size:15px; margin:0 0 10px; font-weight:600; }
.meses { display:flex; gap:6px; align-items:flex-end; height:120px; }
.mes { flex:1; display:flex; flex-direction:column; justify-content:flex-end; align-items:center; gap:4px; height:100%; cursor:pointer; }
.mes .col { flex:1; display:flex; flex-direction:column; justify-content:flex-end; align-items:center; width:100%; }
.mes .num { font-size:10px; color:var(--suave); }
.mes .barra { width:100%; max-width:40px; min-height:2px; background:var(--acento); border-radius:3px 3px 0 0; opacity:.75; }
.mes .et { font-size:10px; color:var(--suave); text-transform:capitalize; }
.mes:focus { outline:1px solid var(--acento); outline-offset:2px; }
.mes:hover .barra { opacity:1; }
#miembrosCaja h2 { font-size:15px; margin:0 0 10px; font-weight:600; }
#miembrosCaja table, #topCaja table { min-width:0; }
#miembrosCaja th:nth-child(1) { width:45%; }
#miembrosCaja th:nth-child(2) { width:18%; }
#miembrosCaja th:nth-child(3) { width:18%; }
#miembrosCaja th:nth-child(4) { width:19%; }
#topCaja th:nth-child(1) { width:60%; }
#topCaja th:nth-child(2) { width:20%; }
#topCaja th:nth-child(3) { width:20%; }
#miembrosCaja th, #miembrosCaja td, #topCaja th, #topCaja td { font-size:12px; padding:6px 8px; }
#topCaja { padding:16px 24px 0; border-top:1px solid var(--borde); margin-top:16px; }
#topCaja h2 { font-size:15px; margin:0 0 10px; font-weight:600; }
#topCaja a { color:var(--acento); text-decoration:none; }
#topCaja a:hover { text-decoration:underline; }
.enlace { background:none; border:none; padding:0; color:var(--acento); font:inherit; cursor:pointer; text-align:left; }
.enlace:hover { text-decoration:underline; }
.enlace:focus { outline:1px solid var(--acento); outline-offset:2px; }
.mini { height:6px; background:var(--acento); opacity:.6; border-radius:3px; margin-top:4px; }
#historialCaja h2 { font-size:15px; margin:0 0 10px; font-weight:600; }
#historialCaja table { min-width:0; }
#historialCaja th, #historialCaja td { font-size:12px; padding:6px 8px; }
.acciones { display:flex; gap:8px; align-items:center; }
.marca.nota { color:#c9a227; border-color:#5a4a22; background:#241f11; }
#ayuda { padding:0 24px 20px; color:var(--suave); font-size:13px; }
#ayuda summary { cursor:pointer; color:var(--texto); }
#ayuda p { margin:8px 0; }
@media print {
  .controles, #ajustes, #stats, #aviso, #mesesCaja, #miembrosCaja, #topCaja,
  #historialCaja, #fueraCaja, #elegido, #version, #ayuda, #tema, [data-idioma], .icono,
  .saltar, thead th .flecha { display:none !important; }
  body { background:#fff; color:#000; }
  #resumen { color:#000; }
  table { min-width:0; }
  thead th { position:static; background:#fff; color:#000; border-bottom:1px solid #000; }
  tbody td { border-bottom:1px solid #ddd; }
  a { color:#000; text-decoration:none; }
}
@media (max-width: 760px) {
  #stats, #aviso, #resumen, #elegido { padding-left:12px; padding-right:12px; }
  .controles { padding-left:12px; padding-right:12px; }
  #mesesCaja, #miembrosCaja, #topCaja, #historialCaja, #fueraCaja { padding-left:12px; padding-right:12px; }
  #ajustes, #ayuda, #version { padding-left:12px; padding-right:12px; }
  input[type=search] { flex:1 1 100%; min-width:0; }
  table { min-width:0; }
  body > table thead th, body > table tbody td { padding:6px 6px; font-size:11px; }
  body > table thead th:nth-child(2) { width:70px; }
  body > table thead th:nth-child(4) { width:90px; }
  body > table thead th:nth-child(5) { width:60px; }
  body > table thead th:nth-child(3), body > table tbody td:nth-child(3),
  body > table thead th:nth-child(6), body > table tbody td:nth-child(6),
  body > table thead th:nth-child(7), body > table tbody td:nth-child(7) { display:none; }
  .nombre { gap:4px; }
  .marca { font-size:10px; padding:0 5px; }
  #historialCaja th, #historialCaja td { font-size:11px; padding:4px 6px; }
  #historialCaja th:nth-child(1) { width:36%; }
  #historialCaja th:nth-child(2) { width:40%; }
  #historialCaja th:nth-child(3) { width:24%; }
  #historialCaja th:nth-child(4), #historialCaja td:nth-child(4) { display:none; }
}
html[data-tema="claro"] {
  --fondo:#f6f7f9; --panel:#ffffff; --borde:#d5dbe3; --texto:#1b2430; --suave:#5c6878;
  --acento:#1a6fa8; --verde:#1d7a3e; --ambar:#8a5a00; --rojo:#b03030;
}
html[data-tema="claro"] tbody td { border-bottom-color:#e6eaf0; }
html[data-tema="claro"] tbody tr.elegido td { background:#eaf3fa; }
html[data-tema="claro"] tbody tr:hover { background:#eef2f7; }
html[data-tema="claro"] .prestado { color:#1d7a3e; border-color:#9fd3b0; background:#eaf7ee; }
html[data-tema="claro"] .propio { color:#5c6878; border-color:#d5dbe3; background:#f1f3f6; }
html[data-tema="claro"] .bloqueado { color:#8a5a00; border-color:#e5c98a; background:#fdf6e3; }
html[data-tema="claro"] .nuevo { color:#1a6fa8; border-color:#a9cfe8; background:#eaf4fb; }
html[data-tema="claro"] .marca.nota { color:#8a5a00; border-color:#e2c98a; background:#fdf6e3; }
html[data-tema="claro"] .fuera { color:#b03030; border-color:#e5a9a9; background:#fdecec; }
html[data-tema="claro"] .aviso { background:#eaf7ee; border-color:#9fd3b0; color:#1d7a3e; }
html[data-tema="claro"] .aviso.ambar { background:#fdf6e3; border-color:#e5c98a; color:#8a5a00; }
html[data-tema="claro"] .atajo { background:#eaf4fb; color:#1a6fa8; border-color:#a9cfe8; }
html[data-tema="claro"] .atajo:hover { background:#dcecf7; }
html[data-tema="claro"] .sec { background:#fff; color:#5c6878; border-color:#d5dbe3; }
html[data-tema="claro"] .sec:hover { background:#f1f3f6; color:#1b2430; }
html[data-tema="claro"] #version { color:#8b98a8; }
#actualizado { margin:4px 0 0; color:var(--suave); font-size:12px; }
#actualizado.viejo { color:var(--ambar); }
.aviso.ambar { background:#241f11; border-color:#5a4a22; color:var(--ambar); }
.aviso.ambar a, .aviso.ambar span { color:var(--ambar); }
.aviso a { float:right; }
</style>
</head>
<body>
<a href="#tablaJuegos" id="saltar" class="saltar" data-t="saltar">Saltar a la tabla</a>
<header>
  <div class="titulo">
    <h1 data-t="titulo">Biblioteca familiar de Steam</h1>
    <p id="stats"></p>
    <p id="actualizado"></p>
  </div>
  <div class="acciones">
    <button type="button" id="tema" class="sec" aria-label="Tema">Oscuro</button>
    <div class="idiomas" role="group" aria-label="Idioma" data-ta="idioma">
      <button type="button" data-idioma="es" aria-pressed="true" title="Español">ES</button>
      <button type="button" data-idioma="en" aria-pressed="false" title="English">EN</button>
    </div>
  </div>
</header>
<div class="aviso" id="aviso" hidden>
  <span id="avisoTexto"></span>
  <button id="verNuevos" type="button" data-t="verNuevos">Ver solo novedades</button>
</div>
<div class="aviso ambar" id="avisoNombres" hidden>
  <span id="avisoNombresTexto"></span>
  <a href="https://steamcommunity.com/dev/apikey" target="_blank" rel="noopener" data-t="pedirClave">consíguela aquí</a>
</div>
<div class="aviso ambar" id="tokenAviso" hidden>
  <span id="tokenAvisoTexto"></span>
  <a href="/" target="_blank" rel="noopener" data-t="abrirAppToken">Abrir la app</a>
</div>
<div class="controles">
  <input id="q" type="search" data-tp="buscar" data-ta="buscarEtiqueta" placeholder="Buscar por nombre… (los acentos dan igual)" autocomplete="off">
  <select id="origen" aria-label="Origen" data-ta="origen">
    <option value="todo" data-t="todo">Todo</option>
    <option value="family" data-t="soloPrestados">Solo prestados</option>
    <option value="own" data-t="soloMios">Solo míos</option>
  </select>
  <select id="duenoFiltro" data-ta="dueno" aria-label="Dueño">
    <option value="todo" data-t="todo">Todo</option>
  </select>
  <select id="estado" aria-label="Estado" data-ta="estado">
    <option value="todo" data-t="cualquierEstado">Cualquier estado</option>
    <option value="jugable" data-t="jugables">Jugables ahora</option>
    <option value="bloqueado" data-t="bloqueados">Bloqueados</option>
    <option value="jugados" data-t="jugados">Ya jugados</option>
    <option value="sinestrenar" data-t="sinEstrenar">Sin estrenar</option>
  </select>
  <select id="orden" aria-label="Orden" data-ta="orden">
    <option value="anadido" data-t="ordenAnadido">Añadido (más reciente)</option>
    <option value="nombre" data-t="ordenNombre">Nombre A-Z</option>
    <option value="horas" data-t="ordenHoras">Más horas jugadas</option>
    <option value="reciente" data-t="ordenReciente">Última sesión</option>
    <option value="dueno" data-t="ordenDueno">Dueño A-Z</option>
  </select>
  <select id="antiguedad" aria-label="Fecha" data-ta="fecha">
    <option value="todo" data-t="cualquierFecha">Cualquier fecha</option>
    <option value="30" data-t="dias30">Añadidos en 30 días</option>
    <option value="90" data-t="dias90">Añadidos en 90 días</option>
    <option value="anio" data-t="esteAnio">Añadidos este año</option>
  </select>
  <label class="check"><input type="checkbox" id="soloNuevos"> <span data-t="soloNuevos">Solo novedades</span></label>
  <label class="check"><input type="checkbox" id="soloFav"> <span data-t="soloFavoritos">Solo favoritos</span></label>
  <label class="check"><input type="checkbox" id="verOcultos"> <span data-t="verOcultos">Mostrar ocultos</span></label>
  <button type="button" id="presetCompras" class="atajo" data-t="preset">Añadidos (90 días)</button>
  <button type="button" id="limpiar" class="sec" data-t="limpiar" hidden>Limpiar filtros</button>
  <button type="button" id="verHistorial" class="sec" data-t="historial">Historial</button>
  <button type="button" id="exportar" class="sec" data-t="exportar">Exportar CSV</button>
  <button type="button" id="sorprende" class="sec" data-t="sorprende">Sorpréndeme</button>
  <button type="button" id="exportarJson" class="sec" data-t="exportarJson">Exportar JSON</button>
  <button type="button" id="copiarResumen" class="sec" data-t="copiarResumen">Copiar resumen</button>
  <button type="button" id="copiarEnlace" class="sec" data-t="copiarEnlace">Copiar enlace</button>
  <button type="button" id="copiarNombres" class="sec" data-t="copiarNombres">Copiar nombres</button>
  <button type="button" id="imprimir" class="sec" data-t="imprimir">Imprimir</button>
</div>
<div id="elegido" role="status" aria-live="polite"></div>
<div id="resumen" aria-live="polite"></div>
<table id="tablaJuegos" tabindex="-1">
  <thead>
    <tr>
      <th scope="col" data-t="juego" data-campo="n" tabindex="0">Juego</th>
      <th scope="col" data-t="dueno" data-campo="d" tabindex="0">Dueño</th>
      <th scope="col" data-t="origen" data-campo="s" tabindex="0">Origen</th>
      <th scope="col" data-t="estado" data-campo="p" tabindex="0">Estado</th>
      <th scope="col" class="der" data-t="tusHoras" data-campo="m" tabindex="0">Tus horas</th>
      <th scope="col" class="der" data-t="ultimaSesion" data-campo="u" tabindex="0">Última sesión</th>
      <th scope="col" class="der" data-t="anadido" data-campo="q" tabindex="0">Añadido</th>
    </tr>
  </thead>
  <tbody id="cuerpo"></tbody>
</table>
<div id="vacio" hidden data-t="vacio">Ningún juego cumple esos filtros.</div>
<section id="fueraCaja" hidden>
  <h2 data-t="fueraTitulo">Ya no están</h2>
  <div id="fueraLista"></div>
</section>
<section id="mesesCaja">
  <h2 data-t="mesesTitulo">Altas por mes</h2>
  <div id="mesesTabla"></div>
</section>
<section id="miembrosCaja">
  <h2 data-t="miembrosTitulo">Por miembro</h2>
  <div id="miembrosTabla"></div>
  <button type="button" id="exportarMiembros" class="sec" data-t="exportarMiembros" style="margin-top:8px">Exportar CSV</button>
</section>
<section id="topCaja">
  <h2 data-t="topTitulo">Más jugados</h2>
  <div id="topTabla"></div>
</section>
<section id="historialCaja" hidden>
  <h2 data-t="historialTitulo">Historial de novedades</h2>
  <div class="controles" style="padding:0 0 10px">
    <input id="hq" type="search" data-tp="historialBuscar" data-ta="buscarEtiqueta" placeholder="Buscar por juego o miembro…" autocomplete="off">
    <select id="hecho" data-ta="tipo" aria-label="Tipo">
      <option value="todo" data-t="todo">Todo</option>
      <option value="nuevo" data-t="nuevo">nuevo</option>
      <option value="fuera" data-t="fuera">fuera</option>
      <option value="nuevo_dueno" data-t="otroDueno">otro dueño</option>
    </select>
    <input id="hdesde" type="date" data-ta="desde" aria-label="Desde">
    <input id="hhasta" type="date" data-ta="hasta" aria-label="Hasta">
    <button type="button" id="limpiarHistorial" class="sec" data-t="limpiar">Limpiar filtros</button>
  </div>
  <div id="historialTabla"></div>
  <button type="button" id="exportarHistorial" class="sec" data-t="exportarHistorial" style="margin-top:10px">Exportar historial</button>
  <button type="button" id="exportarHistorialJson" class="sec" data-t="exportarJson" style="margin-top:10px">Exportar JSON</button>
</section>
<div id="ajustes">
  <label id="compactoCaja" class="check">
    <input type="checkbox" id="compacto" data-ta="compacto">
    <span data-t="compacto">Vista compacta</span>
  </label>
  <label id="cadaCaja" hidden>
    <span data-t="cadaEtiqueta">Actualizar sola cada</span>
    <select id="cada">
      <option value="0" data-t="cadaNo">nunca</option>
      <option value="1">1 h</option>
      <option value="3">3 h</option>
      <option value="6">6 h</option>
      <option value="12">12 h</option>
      <option value="24">24 h</option>
    </select>
  </label>
  <span id="cadaEstado" role="status" aria-live="polite"></span>
  <button type="button" id="guardarAjustes" class="sec" data-t="guardarAjustes">Guardar ajustes</button>
  <button type="button" id="cargarAjustes" class="sec" data-t="cargarAjustes">Cargar ajustes</button>
  <input id="ficheroAjustes" type="file" accept="application/json,.json" hidden>
</div>
<details id="ayuda">
  <summary data-t="ayuda">Ayuda</summary>
  <p data-t="ayudaBuscar">Atajos: / enfoca el buscador, Escape lo limpia y ? abre o cierra esta ayuda.</p>
  <p data-t="ayudaOperadores">Operadores: horas:>10, anio:2026, mes:2026-09, origen:family, estado:jugable, dueno:ana, appid:20, ultima:<30, ultima:>365, ultima:never, nota:si y nota:no.</p>
</details>
<div id="version">Steam Families v__VERSION__ · <a href="#" id="detenerPanel" hidden data-t="detener">Detener la app</a></div>

<script>
const DATOS = __DATOS__;
const FECHA_NOV = __FECHA_NOV__;
const HAY_NOV = __HAY_NOV__;
const ACTUALIZADO = __ACTUALIZADO__;
const SIN_NOMBRE = __SIN_NOMBRE__;
const HISTORIAL = __HISTORIAL__;
const NOVEDADES = __NOVEDADES__;
const NOMBRES = __NOMBRES__;

const TEXTOS = {
  es: {
    titulo: "Biblioteca familiar de Steam",
    saltar: "Saltar a la tabla",
    buscar: "Buscar por nombre o dueño… (horas:>10, anio:2026, ultima:<30)",
    buscarEtiqueta: "Buscar",
    todo: "Todo",
    soloPrestados: "Solo prestados",
    soloMios: "Solo míos",
    cualquierEstado: "Cualquier estado",
    jugables: "Jugables ahora",
    bloqueados: "Bloqueados",
    jugados: "Ya jugados",
    sinEstrenar: "Sin estrenar",
    ordenAnadido: "Añadido (más reciente)",
    ordenNombre: "Nombre A-Z",
    ordenHoras: "Más horas jugadas",
    ordenReciente: "Última sesión",
    ordenDueno: "Dueño A-Z",
    cualquierFecha: "Cualquier fecha",
    dias30: "Añadidos en 30 días",
    dias90: "Añadidos en 90 días",
    esteAnio: "Añadidos este año",
    soloNuevos: "Solo novedades",
    soloFavoritos: "Solo favoritos",
    verOcultos: "Mostrar ocultos",
    favorito: "Favorito",
    quitarFavorito: "Quitar de favoritos",
    ocultar: "Ocultar",
    mostrar: "Mostrar",
    nota: "nota",
    notaAnadir: "Añadir nota",
    notaEditar: "Editar nota",
    notaPrompt: "Nota para",
    notaAyuda: "vacío para borrar",
    conNota: "con nota",
    imprimir: "Imprimir",
    ayuda: "Ayuda",
    ayudaBuscar: "Atajos: / enfoca el buscador, Escape lo limpia y ? abre o cierra esta ayuda.",
    ayudaOperadores: "Operadores: horas:>10, horas:1-2, anio:2026, mes:2026-09, fecha:>2026-01-01, origen:family, estado:jugable, dueno:ana, appid:20, ultima:<30, ultima:>365, ultima:never, nota:si, nota:no, favorito:si y oculto:si.",
    verNuevos: "Ver solo novedades",
    preset: "Añadidos (90 días)",
    limpiar: "Limpiar filtros",
    historial: "Historial",
    historialTitulo: "Historial de novedades",
    exportar: "Exportar CSV",
    exportarJson: "Exportar JSON",
    copiarResumen: "Copiar resumen",
    copiado: "Copiado",
    compacto: "Vista compacta",
    sorprende: "Sorpréndeme",
    teToca: "Te toca",
    copiarEnlace: "Copiar enlace",
    copiarNombres: "Copiar nombres",
    exportarHistorial: "Exportar historial",
    exportarMiembros: "Exportar CSV",
    guardarAjustes: "Guardar ajustes",
    cargarAjustes: "Cargar ajustes",
    ajustesMal: "Ese fichero no es una copia de ajustes válida.",
    cadaEtiqueta: "Actualizar sola cada",
    cadaNo: "nunca",
    cadaGuardado: "Guardado",
    cadaError: "No se pudo guardar",
    historialVacio: "Todavía no hay novedades.",
    historialSinFiltros: "Ninguna novedad cumple esos filtros.",
    historialBuscar: "Buscar por juego o miembro…",
    historialCuenta: "%n% de %m% novedades",
    mostrarMas: "Mostrar más",
    miembrosTitulo: "Por miembro",
    aliasEditar: "Editar nombre",
    aliasPrompt: "Nombre para",
    aliasAyuda: "vacío para volver al de Steam",
    fueraTitulo: "Ya no están",
    horasPropias: "h tuyas",
    topTitulo: "Más jugados",
    filtrarPor: "Filtrar por",
    pulsaFiltrar: "pulsa para filtrar",
    miembro: "Miembro",
    jugablesHeader: "Jugables",
    horasHeader: "Horas",
    total: "Total",
    mesesTitulo: "Altas por mes",
    temaClaro: "Claro",
    temaOscuro: "Oscuro",
    tipo: "Tipo",
    desde: "Desde",
    hasta: "Hasta",
    juego: "Juego",
    dueno: "Dueño",
    origen: "Origen",
    estado: "Estado",
    tusHoras: "Tus horas",
    ultimaSesion: "Última sesión",
    anadido: "Añadido",
    vacio: "Ningún juego cumple esos filtros.",
    juegos: "juegos",
    prestados: "prestados",
    jugablesAhora: "jugables ahora",
    yaJugados: "ya jugados de ellos",
    horasPrestados: "h acumuladas en prestados",
    anadidosAnio: "añadidos este año",
    resumenNovedades: "Novedades desde la última vez",
    juegosNuevos: "juegos nuevos",
    yaNoEstan: "que ya no están",
    actualizado: "Actualizado el",
    haceAhora: "hace un momento",
    haceMin: "hace %n% min",
    haceHoras: "hace %n% h",
    haceUnDia: "hace un día",
    haceDias: "hace %n% días",
    viejo: "datos de hace más de un día: abre la app y actualiza con un token nuevo",
    detener: "Detener la app",
    detenida: "Aplicación detenida",
    detenidaTexto: "Ya puedes cerrar esta pestaña.",
    tokenCaducadoPanel: "La sesión de Steam ha caducado: el panel no se actualizará hasta que abras la app.",
    tokenBloqueadoPanel: "Steam bloquea su fichero de cookies mientras está abierto: abre la app y ciérralo un momento.",
    tokenInvalidoPanel: "El token guardado no se puede leer.",
    tokenCaducaProntoPanel: "La sesión caduca pronto: quedan %n% h.",
    abrirAppToken: "Abrir la app para actualizar",
    sinNombre: "Hay %n% miembros sin nombre.",
    sinNombreUno: "Hay 1 miembro sin nombre.",
    pedirClave: "consíguela aquí",
    marcaPrestado: "prestado",
    marcaTuyo: "tuyo",
    nuevo: "nuevo",
    gratis: "gratis",
    fuera: "fuera",
    masDueno: "+ dueño",
    jugable: "jugable",
    bloqueado: "bloqueado",
    tu: "tú",
    de: "de",
    tipEntro: "Entró después del ",
    tipGratis: "La ficha de Steam lo marca como free-to-play",
    tipAdquirido: "Fecha en la que Steam dice que se adquirió",
    idioma: "Idioma",
    orden: "Orden",
    fecha: "Fecha"
  },
  en: {
    titulo: "Steam family library",
    saltar: "Skip to the table",
    buscar: "Search by name or owner… (horas:>10, anio:2026, ultima:<30)",
    buscarEtiqueta: "Search",
    todo: "All",
    soloPrestados: "Shared with me",
    soloMios: "Only mine",
    cualquierEstado: "Any status",
    jugables: "Playable now",
    bloqueados: "Locked",
    jugados: "Already played",
    sinEstrenar: "Never played",
    ordenAnadido: "Recently added",
    ordenNombre: "Name A-Z",
    ordenHoras: "Most hours played",
    ordenReciente: "Last session",
    ordenDueno: "Owner A-Z",
    cualquierFecha: "Any date",
    dias30: "Added in 30 days",
    dias90: "Added in 90 days",
    esteAnio: "Added this year",
    soloNuevos: "Only new",
    soloFavoritos: "Favourites only",
    verOcultos: "Show hidden",
    favorito: "Favourite",
    quitarFavorito: "Remove from favourites",
    ocultar: "Hide",
    mostrar: "Show",
    nota: "note",
    notaAnadir: "Add note",
    notaEditar: "Edit note",
    notaPrompt: "Note for",
    notaAyuda: "empty to delete",
    conNota: "with a note",
    imprimir: "Print",
    ayuda: "Help",
    ayudaBuscar: "Shortcuts: / focuses the search box, Escape clears it and ? opens or closes this help.",
    ayudaOperadores: "Operators: horas:>10, horas:1-2, anio:2026, mes:2026-09, fecha:>2026-01-01, origen:family, estado:jugable, dueno:ana, appid:20, ultima:<30, ultima:>365, ultima:never, nota:si, nota:no, favorito:si and oculto:si.",
    verNuevos: "Show only new",
    preset: "Added (90 days)",
    limpiar: "Clear filters",
    historial: "History",
    historialTitulo: "Changes history",
    exportar: "Export CSV",
    exportarJson: "Export JSON",
    copiarResumen: "Copy summary",
    copiado: "Copied",
    compacto: "Compact view",
    sorprende: "Surprise me",
    teToca: "You play",
    copiarEnlace: "Copy link",
    copiarNombres: "Copy names",
    exportarHistorial: "Export history",
    exportarMiembros: "Export CSV",
    guardarAjustes: "Save settings",
    cargarAjustes: "Load settings",
    ajustesMal: "That file is not a valid settings backup.",
    cadaEtiqueta: "Auto-update every",
    cadaNo: "never",
    cadaGuardado: "Saved",
    cadaError: "Could not save",
    historialVacio: "No changes yet.",
    historialSinFiltros: "No change matches those filters.",
    historialBuscar: "Search by game or member…",
    historialCuenta: "%n% of %m% changes",
    mostrarMas: "Show more",
    miembrosTitulo: "By member",
    aliasEditar: "Edit name",
    aliasPrompt: "Name for",
    aliasAyuda: "empty to use the Steam name",
    fueraTitulo: "No longer there",
    horasPropias: "h yours",
    topTitulo: "Most played",
    filtrarPor: "Filter by",
    pulsaFiltrar: "click to filter",
    miembro: "Member",
    jugablesHeader: "Playable",
    horasHeader: "Hours",
    total: "Total",
    mesesTitulo: "Added per month",
    temaClaro: "Light",
    temaOscuro: "Dark",
    tipo: "Type",
    desde: "From",
    hasta: "To",
    juego: "Game",
    dueno: "Owner",
    origen: "Source",
    estado: "Status",
    tusHoras: "Your hours",
    ultimaSesion: "Last session",
    anadido: "Added",
    vacio: "No game matches those filters.",
    juegos: "games",
    prestados: "shared with you",
    jugablesAhora: "playable now",
    yaJugados: "of them played",
    horasPrestados: "h played in shared games",
    anadidosAnio: "added this year",
    resumenNovedades: "Changes since last run",
    juegosNuevos: "new games",
    yaNoEstan: "gone",
    actualizado: "Updated",
    haceAhora: "just now",
    haceMin: "%n% min ago",
    haceHoras: "%n% h ago",
    haceUnDia: "1 day ago",
    haceDias: "%n% days ago",
    viejo: "data is over a day old: open the app and update with a new token",
    detener: "Stop the app",
    detenida: "Application stopped",
    detenidaTexto: "You can close this tab now.",
    tokenCaducadoPanel: "The Steam session has expired: the dashboard will not update until you open the app.",
    tokenBloqueadoPanel: "Steam locks its cookie file while it is open: open the app and close it for a moment.",
    tokenInvalidoPanel: "The stored token cannot be read.",
    tokenCaducaProntoPanel: "The session expires soon: %n% h left.",
    abrirAppToken: "Open the app to update",
    sinNombre: "%n% members have no name yet.",
    sinNombreUno: "1 member has no name yet.",
    pedirClave: "get one here",
    marcaPrestado: "shared",
    marcaTuyo: "yours",
    nuevo: "new",
    gratis: "free",
    fuera: "gone",
    masDueno: "+ owner",
    jugable: "playable",
    bloqueado: "locked",
    tu: "you",
    de: "of",
    tipEntro: "Added after ",
    tipGratis: "Steam lists it as free-to-play",
    tipAdquirido: "Date Steam reports it was acquired",
    idioma: "Language",
    orden: "Sort by",
    fecha: "Date"
  }
};

function idiomaInicial() {
  try {
    const guardado = localStorage.getItem("sf-idioma");
    if (guardado === "es" || guardado === "en") return guardado;
  } catch (e) {}
  const navegador = (navigator.language || "es").toLowerCase();
  return navegador.startsWith("es") ? "es" : "en";
}
let IDIOMA = idiomaInicial();
const T = clave => (TEXTOS[IDIOMA] && TEXTOS[IDIOMA][clave]) || TEXTOS.es[clave] || clave;
const LOCALE = () => IDIOMA === "es" ? "es-ES" : "en-GB";
const num = opciones => new Intl.NumberFormat(LOCALE(), opciones || {});
const numero = n => num().format(n);
const horas = m => num({minimumFractionDigits: 1, maximumFractionDigits: 1}).format(m / 60);
const fecha = u => u ? u.split("-").reverse().join("/") : "";
const fechaHora = s => {
  const m = /^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})/.exec(s || "");
  return m ? m[3] + "/" + m[2] + "/" + m[1] + " " + m[4] + ":" + m[5] : (s || "");
};

const plano = s => s.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
function analizaConsulta(texto) {
  const resto = [];
  let horas = null;
  let anio = null;
  let origen = null;
  let estado = null;
  let dueno = null;
  let appid = null;
  let ultima = null;
  let mes = null;
  let nota = null;
  let fecha = null;
  let favorito = null;
  let oculto = null;
  (texto || "").split(/\s+/).forEach(t => {
    const h = /^horas:([<>])(\d+(?:[.,]\d+)?)$/i.exec(t);
    if (h) {
      horas = {signo: h[1], valor: parseFloat(h[2].replace(",", "."))};
      return;
    }
    const rango = /^horas:(\d+(?:[.,]\d+)?)-(\d+(?:[.,]\d+)?)$/i.exec(t);
    if (rango) {
      horas = {min: parseFloat(rango[1].replace(",", ".")),
               max: parseFloat(rango[2].replace(",", "."))};
      return;
    }
    const a = /^anio:(\d{4})$/i.exec(t);
    if (a) {
      anio = a[1];
      return;
    }
    const o = /^origen:(family|own)$/i.exec(t);
    if (o) {
      origen = o[1].toLowerCase();
      return;
    }
    const e = /^estado:(jugable|bloqueado|jugados|sinestrenar)$/i.exec(t);
    if (e) {
      estado = e[1].toLowerCase();
      return;
    }
    const d = /^dueno:(.+)$/i.exec(t);
    if (d) {
      dueno = plano(d[1]);
      return;
    }
    const id = /^appid:(\d+)$/i.exec(t);
    if (id) {
      appid = id[1];
      return;
    }
    const u = /^ultima:(never|<(\d+)|>(\d+))$/i.exec(t);
    if (u) {
      ultima = u[1].toLowerCase() === "never"
        ? {modo: "never"}
        : {signo: u[2] ? "<" : ">", dias: Number(u[2] || u[3])};
      return;
    }
    const m = /^mes:(\d{4}-\d{2})$/i.exec(t);
    if (m) {
      mes = m[1];
      return;
    }
    const n = /^nota:(si|no)$/i.exec(t);
    if (n) {
      nota = n[1].toLowerCase();
      return;
    }
    const f = /^fecha:([<>])(\d{4}-\d{2}-\d{2})$/i.exec(t);
    if (f) {
      fecha = {signo: f[1], valor: f[2]};
      return;
    }
    const fr = /^fecha:(\d{4}-\d{2}-\d{2})\.\.(\d{4}-\d{2}-\d{2})$/i.exec(t);
    if (fr) {
      fecha = {min: fr[1], max: fr[2]};
      return;
    }
    const fo = /^(favorito|oculto):(si|no)$/i.exec(t);
    if (fo) {
      if (fo[1].toLowerCase() === "favorito") favorito = fo[2].toLowerCase();
      else oculto = fo[2].toLowerCase();
      return;
    }
    if (t) resto.push(t);
  });
  return {texto: resto.join(" "), horas, anio, origen, estado, dueno, appid,
          ultima, mes, nota, fecha, favorito, oculto};
}

function preparaBusqueda() {
  DATOS.forEach(d => {
    const dueno = duenoDe(d);
    const enIngles = dueno.replace(/Miembro (\d+)/g, "Member $1");
    const enEspanol = dueno.replace(/Member (\d+)/g, "Miembro $1");
    const propio = d.d === "tú" ? T("tu") : "";
    d.b = plano([d.n, d.d || "", dueno, enIngles, enEspanol, propio,
                 NOTAS[d.a] || ""].join(" "));
  });
}

function pintaDuenos() {
  const sel = $("duenoFiltro");
  const actual = sel.value || "todo";
  const hashes = new Set();
  DATOS.forEach(d => (d.o || []).forEach(h => hashes.add(h)));
  const opciones = [...hashes].map(h => {
    return {h, nombre: nombreMiembro(h)};
  }).sort((a, b) => compara(a.nombre, b.nombre));
  sel.replaceChildren();
  const todo = document.createElement("option");
  todo.value = "todo";
  todo.textContent = T("todo");
  sel.appendChild(todo);
  opciones.forEach(o => {
    const op = document.createElement("option");
    op.value = o.h;
    op.textContent = o.nombre;
    sel.appendChild(op);
  });
  sel.value = [...sel.options].some(o => o.value === actual) ? actual : "todo";
}

const MOTIVOS = {
  "excluido por el dueno": {es: "excluido por el dueño", en: "excluded by the owner"},
  "no se puede compartir": {es: "no se puede compartir", en: "can't be shared"},
  "restringido por region o drm": {es: "restringido por región o DRM", en: "region or DRM restricted"}
};
function motivo(texto) {
  const clave = plano(texto || "");
  if (MOTIVOS[clave]) return MOTIVOS[clave][IDIOMA];
  const desconocido = /^desconocido \((\d+)\)$/.exec(clave);
  if (desconocido) return IDIOMA === "es" ? "desconocido (" + desconocido[1] + ")" : "unknown (" + desconocido[1] + ")";
  return texto || T("bloqueado");
}

const $ = id => document.getElementById(id);
const cuerpo = $("cuerpo");
const CLAVE_TEMA = "sf-tema";
let TEMA = document.documentElement.dataset.tema === "claro" ? "claro" : "oscuro";
let TEMA_MANUAL = false;
try { TEMA_MANUAL = !!localStorage.getItem(CLAVE_TEMA); } catch (e) {}

function aplicaTema() {
  document.documentElement.dataset.tema = TEMA;
  const boton = $("tema");
  boton.textContent = TEMA === "claro" ? T("temaOscuro") : T("temaClaro");
  boton.setAttribute("aria-label", boton.textContent);
}
const CLAVE_COMPACTO = "sf-compacto";
const CLAVE_HISTORIAL = "sf-historial";
let COMPACTO = false;
try { COMPACTO = localStorage.getItem(CLAVE_COMPACTO) === "1"; } catch (e) {}

function aplicaCompacto() {
  document.body.classList.toggle("compacto", COMPACTO);
  $("compacto").checked = COMPACTO;
}
const CLAVE_FILTROS = "sf-filtros";
const CLAVE_FAV = "sf-favoritos";
const CLAVE_OCULTOS = "sf-ocultos";
const CLAVE_NOTAS = "sf-notas";
const CLAVE_ALIAS = "sf-alias";
const CLAVE_HISTORIAL_FILTROS = "sf-historial-filtros";
let ORDEN_CABECERA = null;
let MIEMBROS_ACTUAL = [];
let ORDEN_MIEMBROS = {campo: "j", dir: "desc"};
let ORDEN_HISTORIAL = {campo: "f", dir: "desc"};

function cargaLista(clave) {
  try {
    const v = JSON.parse(localStorage.getItem(clave) || "[]");
    return Array.isArray(v) ? v.map(String) : [];
  } catch (e) {
    return [];
  }
}

function guardaLista(clave, conjunto) {
  try {
    localStorage.setItem(clave, JSON.stringify([...conjunto]));
  } catch (e) {}
}

function cargaNotas() {
  try {
    const v = JSON.parse(localStorage.getItem(CLAVE_NOTAS) || "{}");
    if (!v || typeof v !== "object" || Array.isArray(v)) return {};
    const salida = {};
    Object.entries(v).forEach(([clave, texto]) => {
      if (typeof texto === "string" && texto.trim()) {
        salida[String(clave)] = texto.trim().slice(0, 500);
      }
    });
    return salida;
  } catch (e) {
    return {};
  }
}

function guardaNotas() {
  try {
    localStorage.setItem(CLAVE_NOTAS, JSON.stringify(NOTAS));
  } catch (e) {}
}

function cargaAlias() {
  try {
    const v = JSON.parse(localStorage.getItem(CLAVE_ALIAS) || "{}");
    if (!v || typeof v !== "object" || Array.isArray(v)) return {};
    const salida = {};
    Object.entries(v).forEach(([h, nombre]) => {
      if (typeof nombre === "string" && nombre.trim()) {
        salida[String(h)] = nombre.trim().slice(0, 40);
      }
    });
    return salida;
  } catch (e) {
    return {};
  }
}

function guardaAlias() {
  try {
    localStorage.setItem(CLAVE_ALIAS, JSON.stringify(ALIAS));
  } catch (e) {}
}

let FAVORITOS = new Set(cargaLista(CLAVE_FAV));
let OCULTOS = new Set(cargaLista(CLAVE_OCULTOS));
let NOTAS = cargaNotas();
let ALIAS = cargaAlias();
const YO = Object.keys(NOMBRES).find(h => NOMBRES[h] === "tú") || "";

function nombreMiembro(h) {
  let nombre = ALIAS[h] || NOMBRES[h] || h;
  if (nombre === "tú" || nombre === "tu") return T("tu");
  const miembro = /^Miembro (\d+)$/.exec(nombre);
  if (miembro && IDIOMA === "en") return "Member " + miembro[1];
  return nombre;
}

function duenoDe(d) {
  const hashes = d.o || [];
  if (!hashes.length) return d.d || "";
  const otros = hashes.filter(h => h !== YO).map(nombreMiembro).filter(Boolean).sort(compara);
  if (otros.length) return otros.join(", ");
  return hashes.includes(YO) ? T("tu") : (d.d || "");
}
let LISTA_ACTUAL = [];
let HISTORIAL_ACTUAL = [];
let HISTORIAL_VISIBLE = 100;

const compara = (a, b) => a.localeCompare(b, IDIOMA);

function cargaFiltros() {
  try {
    const g = JSON.parse(localStorage.getItem(CLAVE_FILTROS) || "{}");
    if (["todo", "family", "own"].includes(g.origen)) $("origen").value = g.origen;
    if (["todo", "jugable", "bloqueado", "jugados", "sinestrenar"].includes(g.estado)) $("estado").value = g.estado;
    if (["anadido", "nombre", "horas", "reciente", "dueno"].includes(g.orden)) $("orden").value = g.orden;
    if (["todo", "30", "90", "anio"].includes(g.antiguedad)) $("antiguedad").value = g.antiguedad;
    if (typeof g.soloNuevos === "boolean") $("soloNuevos").checked = g.soloNuevos;
    if (typeof g.soloFav === "boolean") $("soloFav").checked = g.soloFav;
    if (typeof g.verOcultos === "boolean") $("verOcultos").checked = g.verOcultos;
    if (typeof g.dueno === "string" &&
        [...$("duenoFiltro").options].some(o => o.value === g.dueno)) {
      $("duenoFiltro").value = g.dueno;
    }
    if (typeof g.q === "string") $("q").value = g.q.slice(0, 200);
    if (g.cabecera && typeof g.cabecera.campo === "string" &&
        ["n", "d", "s", "p", "m", "u", "q"].includes(g.cabecera.campo) &&
        ["asc", "desc"].includes(g.cabecera.dir)) {
      ORDEN_CABECERA = {campo: g.cabecera.campo, dir: g.cabecera.dir};
    }
  } catch (e) {}
}

function guardaFiltros() {
  try {
    localStorage.setItem(CLAVE_FILTROS, JSON.stringify({
      origen: $("origen").value,
      estado: $("estado").value,
      orden: $("orden").value,
      antiguedad: $("antiguedad").value,
      soloNuevos: $("soloNuevos").checked,
      soloFav: $("soloFav").checked,
      verOcultos: $("verOcultos").checked,
      dueno: $("duenoFiltro").value,
      q: $("q").value,
      cabecera: ORDEN_CABECERA
    }));
  } catch (e) {}
}

function cargaFiltrosHistorial() {
  try {
    const g = JSON.parse(localStorage.getItem(CLAVE_HISTORIAL_FILTROS) || "{}");
    if (typeof g.q === "string") $("hq").value = g.q.slice(0, 200);
    if (["todo", "nuevo", "fuera", "nuevo_dueno"].includes(g.tipo)) $("hecho").value = g.tipo;
    if (typeof g.desde === "string") $("hdesde").value = g.desde;
    if (typeof g.hasta === "string") $("hhasta").value = g.hasta;
  } catch (e) {}
}

function guardaFiltrosHistorial() {
  try {
    localStorage.setItem(CLAVE_HISTORIAL_FILTROS, JSON.stringify({
      q: $("hq").value,
      tipo: $("hecho").value,
      desde: $("hdesde").value,
      hasta: $("hhasta").value
    }));
  } catch (e) {}
}

function aplicaHash() {
  const texto = location.hash.replace(/^#/, "");
  if (!texto) return;
  const p = new URLSearchParams(texto);
  if (p.has("q")) $("q").value = p.get("q").slice(0, 200);
  if (["todo", "family", "own"].includes(p.get("origen"))) {
    $("origen").value = p.get("origen");
  }
  if (["todo", "jugable", "bloqueado", "jugados", "sinestrenar"].includes(p.get("estado"))) {
    $("estado").value = p.get("estado");
  }
  if (["anadido", "nombre", "horas", "reciente", "dueno"].includes(p.get("orden"))) {
    $("orden").value = p.get("orden");
  }
  if (["todo", "30", "90", "anio"].includes(p.get("antiguedad"))) {
    $("antiguedad").value = p.get("antiguedad");
  }
  if (p.has("dueno") &&
      [...$("duenoFiltro").options].some(o => o.value === p.get("dueno"))) {
    $("duenoFiltro").value = p.get("dueno");
  }
  ["nuevos", "fav", "ocultos"].forEach((clave, i) => {
    const control = [$("soloNuevos"), $("soloFav"), $("verOcultos")][i];
    control.checked = p.get(clave) === "1";
  });
  if (["n", "d", "s", "p", "m", "u", "q"].includes(p.get("campo")) &&
      ["asc", "desc"].includes(p.get("dir"))) {
    ORDEN_CABECERA = {campo: p.get("campo"), dir: p.get("dir")};
  }
}

function guardaHash() {
  const p = new URLSearchParams();
  const q = $("q").value.trim();
  if (q) p.set("q", q.slice(0, 200));
  if ($("origen").value !== "todo") p.set("origen", $("origen").value);
  if ($("duenoFiltro").value !== "todo") p.set("dueno", $("duenoFiltro").value);
  if ($("estado").value !== "todo") p.set("estado", $("estado").value);
  if ($("orden").value !== "anadido") p.set("orden", $("orden").value);
  if ($("antiguedad").value !== "todo") p.set("antiguedad", $("antiguedad").value);
  if ($("soloNuevos").checked) p.set("nuevos", "1");
  if ($("soloFav").checked) p.set("fav", "1");
  if ($("verOcultos").checked) p.set("ocultos", "1");
  if (ORDEN_CABECERA) {
    p.set("campo", ORDEN_CABECERA.campo);
    p.set("dir", ORDEN_CABECERA.dir);
  }
  const texto = p.toString();
  try {
    history.replaceState(null, "", location.pathname + location.search + (texto ? "#" + texto : ""));
  } catch (e) {
    if (texto) {
      try { location.hash = texto; } catch (e2) {}
    }
  }
}

function pintaFlechas() {
  document.querySelectorAll("thead th[data-campo]").forEach(th => {
    const flecha = th.querySelector(".flecha");
    if (flecha) flecha.remove();
    const activo = ORDEN_CABECERA && ORDEN_CABECERA.campo === th.dataset.campo;
    th.setAttribute("aria-sort", activo
      ? (ORDEN_CABECERA.dir === "asc" ? "ascending" : "descending") : "none");
    if (activo) {
      const s = document.createElement("span");
      s.className = "flecha";
      s.textContent = ORDEN_CABECERA.dir === "asc" ? "▲" : "▼";
      th.appendChild(s);
    }
  });
}

function ordenaPorCabecera(lista) {
  const campo = ORDEN_CABECERA.campo;
  const signo = ORDEN_CABECERA.dir === "asc" ? 1 : -1;
  lista.sort((a, b) => {
    let x = a[campo];
    let y = b[campo];
    if (campo === "p") { x = x ? 1 : 0; y = y ? 1 : 0; }
    if ((campo === "u" || campo === "q") && !x !== !y) return x ? -1 : 1;
    const orden = (typeof x === "number" && typeof y === "number")
      ? x - y
      : compara(String(x || ""), String(y || ""));
    return orden * signo || compara(a.n, b.n);
  });
}

const totales = {
  juegos: DATOS.length,
  prestados: DATOS.filter(d => d.s === "family").length,
  jugables: DATOS.filter(d => d.s === "family" && d.p).length,
  horas: DATOS.filter(d => d.s === "family").reduce((a, d) => a + d.m, 0),
  horasPropias: DATOS.filter(d => d.s === "own").reduce((a, d) => a + d.m, 0),
  jugados: DATOS.filter(d => d.s === "family" && d.m > 0).length
};
const hoyISO = new Date().toISOString().slice(0, 10);
const isoDias = n => new Date(Date.now() - n * 86400000).toISOString().slice(0, 10);
const recientesAnio = DATOS.filter(d => d.q && d.q >= hoyISO.slice(0, 4) + "-01-01").length;

function pintaStats() {
  const conNota = DATOS.filter(d => NOTAS[d.a]).length;
  $("stats").innerHTML = [
    "<b>" + numero(totales.juegos) + "</b> " + T("juegos"),
    "<b>" + numero(totales.prestados) + "</b> " + T("prestados"),
    "<b>" + numero(totales.jugables) + "</b> " + T("jugablesAhora"),
    "<b>" + numero(totales.jugados) + "</b> " + T("yaJugados"),
    "<b>" + horas(totales.horas) + "</b> " + T("horasPrestados"),
    "<b>" + numero(recientesAnio) + "</b> " + T("anadidosAnio")
  ].concat(totales.horasPropias > 0
    ? ["<b>" + horas(totales.horasPropias) + "</b> " + T("horasPropias")]
    : []).concat(conNota ? ["<b>" + numero(conNota) + "</b> " + T("conNota")] : [])
   .join(" &middot; ");
}

function pintaAviso() {
  if (!HAY_NOV) { $("aviso").hidden = true; return; }
  const eventos = NOVEDADES || [];
  const nuevos = eventos.length
    ? eventos.filter(e => e.evento === "nuevo").length
    : DATOS.filter(d => d.w === "nuevo").length;
  const fuera = eventos.length
    ? eventos.filter(e => e.evento === "fuera").length
    : DATOS.filter(d => d.w === "fuera").length;
  $("aviso").hidden = false;
  $("avisoTexto").textContent = T("resumenNovedades") + " (" + fechaHora(FECHA_NOV) + "): " +
    nuevos + " " + T("juegosNuevos") + ", " + fuera + " " + T("yaNoEstan") + ".";
}

function pintaFuera() {
  const fuera = (NOVEDADES || []).filter(e => e.evento === "fuera");
  $("fueraCaja").hidden = fuera.length === 0;
  if (!fuera.length) {
    $("fueraLista").replaceChildren();
    return;
  }
  const ul = document.createElement("ul");
  fuera.forEach(e => {
    const li = document.createElement("li");
    const quien = e.quien ? " (" + e.quien + ")" : "";
    li.textContent = (e.nombre || "") + quien;
    ul.appendChild(li);
  });
  $("fueraLista").replaceChildren(ul);
}

function pintaTitulo() {
  const lista = NOVEDADES || [];
  const nuevos = HAY_NOV
    ? (lista.length ? lista.filter(e => e.evento === "nuevo").length
                    : DATOS.filter(d => d.w === "nuevo").length)
    : 0;
  document.title = (nuevos ? "(" + nuevos + ") " : "") + T("titulo");
}

function sorprende() {
  if (!LISTA_ACTUAL.length) return;
  const d = LISTA_ACTUAL[Math.floor(Math.random() * LISTA_ACTUAL.length)];
  document.querySelectorAll("#cuerpo tr.elegido").forEach(tr => tr.classList.remove("elegido"));
  const fila = document.querySelector('#cuerpo tr[data-appid="' + d.a + '"]');
  if (fila) {
    fila.classList.add("elegido");
    fila.scrollIntoView({block: "center", behavior: "smooth"});
  }
  const quien = duenoDe(d);
  const dueno = quien ? " (" + quien + ")" : "";
  $("elegido").textContent = T("teToca") + " " + d.n + dueno;
}

function pinta() {
  $("elegido").textContent = "";
  const consulta = analizaConsulta($("q").value.trim());
  const palabras = plano(consulta.texto).split(/\s+/).filter(Boolean);
  const origen = $("origen").value;
  const dueno = $("duenoFiltro").value;
  const estado = $("estado").value;
  const orden = $("orden").value;
  const antiguedad = $("antiguedad").value;
  const soloNuevos = $("soloNuevos").checked;
  const soloFav = $("soloFav").checked;
  const verOcultos = $("verOcultos").checked;
  const filtrando = !!palabras.length || !!consulta.horas || !!consulta.anio || !!consulta.origen ||
    !!consulta.estado || !!consulta.dueno || !!consulta.appid || !!consulta.ultima ||
    !!consulta.mes || !!consulta.nota || !!consulta.fecha || !!consulta.favorito ||
    !!consulta.oculto || origen !== "todo" || dueno !== "todo" || estado !== "todo" ||
    antiguedad !== "todo" || soloNuevos || soloFav || verOcultos || !!ORDEN_CABECERA;
  $("limpiar").hidden = !filtrando;

  let corte = "";
  if (antiguedad === "30") corte = isoDias(30);
  else if (antiguedad === "90") corte = isoDias(90);
  else if (antiguedad === "anio") corte = hoyISO.slice(0, 4) + "-01-01";

  let lista = DATOS.filter(d => {
    if (palabras.length && !palabras.every(p => d.b.includes(p))) return false;
    if (consulta.horas) {
      const jugadas = d.m / 60;
      if ("min" in consulta.horas) {
        if (jugadas < consulta.horas.min || jugadas > consulta.horas.max) return false;
      } else {
        const signo = consulta.horas.signo === ">" ? jugadas > consulta.horas.valor
          : jugadas < consulta.horas.valor;
        if (!signo) return false;
      }
    }
    if (consulta.anio && (!d.q || d.q.slice(0, 4) !== consulta.anio)) return false;
    if (consulta.mes && (!d.q || d.q.slice(0, 7) !== consulta.mes)) return false;
    if (consulta.appid && d.a !== consulta.appid) return false;
    if (consulta.nota === "si" && !NOTAS[d.a]) return false;
    if (consulta.nota === "no" && NOTAS[d.a]) return false;
    if (consulta.fecha) {
      if (!d.q) return false;
      if (consulta.fecha.min) {
        if (d.q < consulta.fecha.min || d.q > consulta.fecha.max) return false;
      } else {
        const ok = consulta.fecha.signo === ">" ? d.q > consulta.fecha.valor
          : d.q < consulta.fecha.valor;
        if (!ok) return false;
      }
    }
    if (consulta.favorito === "si" && !FAVORITOS.has(d.a)) return false;
    if (consulta.favorito === "no" && FAVORITOS.has(d.a)) return false;
    if (consulta.oculto === "si" && !OCULTOS.has(d.a)) return false;
    if (consulta.oculto === "no" && OCULTOS.has(d.a)) return false;
    if (consulta.ultima) {
      if (consulta.ultima.modo === "never") {
        if (d.u) return false;
      } else {
        if (!d.u) return false;
        const dias = (Date.now() - Date.parse(d.u + "T00:00:00")) / 86400000;
        const cumple = consulta.ultima.signo === "<"
          ? dias < consulta.ultima.dias : dias > consulta.ultima.dias;
        if (!cumple) return false;
      }
    }
    if (consulta.origen && d.s !== consulta.origen) return false;
    if (consulta.estado) {
      if (consulta.estado === "jugable" && !d.p) return false;
      if (consulta.estado === "bloqueado" && d.p) return false;
      if (consulta.estado === "jugados" && d.m === 0) return false;
      if (consulta.estado === "sinestrenar" && d.m > 0) return false;
    }
    if (consulta.dueno) {
      const nombres = [duenoDe(d), d.d || ""].map(plano);
      if (!nombres.some(n => n.includes(consulta.dueno))) return false;
    }
    if (origen !== "todo" && d.s !== origen) return false;
    if (dueno !== "todo" && !(d.o || []).includes(dueno)) return false;
    if (soloNuevos && d.w !== "nuevo") return false;
    if (soloFav && !FAVORITOS.has(d.a)) return false;
    if (!verOcultos && !consulta.oculto && OCULTOS.has(d.a)) return false;
    if (corte && !(d.q && d.q >= corte)) return false;
    switch (estado) {
      case "jugable": if (!d.p) return false; break;
      case "bloqueado": if (d.p) return false; break;
      case "jugados": if (d.m === 0) return false; break;
      case "sinestrenar": if (d.m > 0) return false; break;
    }
    return true;
  });

  if (ORDEN_CABECERA) ordenaPorCabecera(lista);
  else if (orden === "anadido") lista.sort((a, b) => (b.q || "").localeCompare(a.q || "") || compara(a.n, b.n));
  else if (orden === "horas") lista.sort((a, b) => b.m - a.m || compara(a.n, b.n));
  else if (orden === "reciente") lista.sort((a, b) => (b.u || "").localeCompare(a.u || "") || compara(a.n, b.n));
  else if (orden === "dueno") lista.sort((a, b) => compara(a.d || "zz", b.d || "zz") || compara(a.n, b.n));
  else lista.sort((a, b) => compara(a.n, b.n));

  pintaFlechas();
  guardaFiltros();
  guardaHash();
  LISTA_ACTUAL = lista;

  $("resumen").textContent = numero(lista.length) + " " + T("de") + " " + numero(DATOS.length) + " " + T("juegos");
  $("vacio").hidden = lista.length > 0;

  const frag = document.createDocumentFragment();
  for (const d of lista) {
    const tr = document.createElement("tr");
    tr.dataset.appid = d.a;

    const td1 = document.createElement("td");
    const cont = document.createElement("div");
    cont.className = "nombre";
    const a = document.createElement("a");
    a.href = "https://store.steampowered.com/app/" + d.a;
    a.target = "_blank";
    a.rel = "noopener";
    a.textContent = d.n;
    a.title = d.n;
    cont.appendChild(a);
    if (d.w === "nuevo") {
      const b = document.createElement("span");
      b.className = "marca nuevo";
      b.textContent = T("nuevo");
      b.title = T("tipEntro") + d.wf;
      cont.appendChild(b);
      if (d.g) {
        const g = document.createElement("span");
        g.className = "marca dim";
        g.textContent = T("gratis");
        g.title = T("tipGratis");
        cont.appendChild(g);
      }
    } else if (d.w === "fuera") {
      const b = document.createElement("span");
      b.className = "marca fuera";
      b.textContent = T("fuera");
      cont.appendChild(b);
    } else if (d.w === "nuevo_dueno") {
      const b = document.createElement("span");
      b.className = "marca nuevo";
      b.textContent = T("masDueno");
      cont.appendChild(b);
    }
    if (NOTAS[d.a]) {
      const b = document.createElement("span");
      b.className = "marca nota";
      b.textContent = T("nota");
      b.title = NOTAS[d.a];
      cont.appendChild(b);
    }

    const fav = document.createElement("button");
    fav.type = "button";
    fav.className = "icono";
    fav.dataset.fav = d.a;
    fav.textContent = FAVORITOS.has(d.a) ? "★" : "☆";
    fav.title = FAVORITOS.has(d.a) ? T("quitarFavorito") : T("favorito");
    fav.setAttribute("aria-label", fav.title);
    fav.setAttribute("aria-pressed", String(FAVORITOS.has(d.a)));
    fav.addEventListener("click", () => {
      if (FAVORITOS.has(d.a)) FAVORITOS.delete(d.a); else FAVORITOS.add(d.a);
      guardaLista(CLAVE_FAV, FAVORITOS);
      pinta();
    });
    cont.appendChild(fav);

    const ocultar = document.createElement("button");
    ocultar.type = "button";
    ocultar.className = "icono";
    ocultar.dataset.ocultar = d.a;
    ocultar.textContent = OCULTOS.has(d.a) ? "↺" : "✕";
    ocultar.title = OCULTOS.has(d.a) ? T("mostrar") : T("ocultar");
    ocultar.setAttribute("aria-label", ocultar.title);
    ocultar.addEventListener("click", () => {
      if (OCULTOS.has(d.a)) OCULTOS.delete(d.a); else OCULTOS.add(d.a);
      guardaLista(CLAVE_OCULTOS, OCULTOS);
      pinta();
    });
    cont.appendChild(ocultar);

    const botonNota = document.createElement("button");
    botonNota.type = "button";
    botonNota.className = "icono notaBoton" + (NOTAS[d.a] ? " conNota" : "");
    botonNota.dataset.nota = d.a;
    botonNota.textContent = "✎";
    botonNota.title = NOTAS[d.a] ? T("notaEditar") : T("notaAnadir");
    botonNota.setAttribute("aria-label", botonNota.title +
      (NOTAS[d.a] ? ": " + NOTAS[d.a].slice(0, 100) : ""));
    botonNota.addEventListener("click", () => editaNota(d.a, d.n));
    cont.appendChild(botonNota);
    if (OCULTOS.has(d.a)) tr.classList.add("oculto");

    td1.appendChild(cont);

    const td2 = document.createElement("td");
    td2.className = "dim";
    const quien = duenoDe(d);
    td2.textContent = quien;
    td2.title = quien;

    const td3 = document.createElement("td");
    const m3 = document.createElement("span");
    m3.className = "marca " + (d.s === "family" ? "prestado" : "propio");
    m3.textContent = d.s === "family" ? T("marcaPrestado") : T("marcaTuyo");
    td3.appendChild(m3);

    const td4 = document.createElement("td");
    if (!d.p) {
      const m4 = document.createElement("span");
      m4.className = "marca bloqueado";
      m4.textContent = motivo(d.e);
      m4.title = m4.textContent;
      td4.appendChild(m4);
    } else {
      const sp = document.createElement("span");
      sp.className = "dim";
      sp.textContent = T("jugable");
      td4.appendChild(sp);
    }

    const td5 = document.createElement("td");
    td5.className = "der" + (d.m === 0 ? " dim" : "");
    td5.textContent = d.m > 0 ? horas(d.m) + " h" : "";

    const td6 = document.createElement("td");
    td6.className = "der dim";
    td6.textContent = fecha(d.u);

    const td7 = document.createElement("td");
    td7.className = "der dim";
    td7.textContent = fecha(d.q);
    td7.title = T("tipAdquirido");

    tr.append(td1, td2, td3, td4, td5, td6, td7);
    frag.appendChild(tr);
  }
  cuerpo.replaceChildren(frag);
}

function relativo(iso) {
  const t = Date.parse(iso);
  if (!isFinite(t)) return "";
  const minutos = Math.max(0, Math.floor((Date.now() - t) / 60000));
  if (minutos < 1) return T("haceAhora");
  if (minutos < 60) return T("haceMin").replace("%n%", numero(minutos));
  const horas = Math.floor(minutos / 60);
  if (horas < 24) return T("haceHoras").replace("%n%", numero(horas));
  const dias = Math.floor(horas / 24);
  return dias === 1 ? T("haceUnDia") : T("haceDias").replace("%n%", numero(dias));
}

function pintaActualizado() {
  const el = $("actualizado");
  if (!ACTUALIZADO) { el.textContent = ""; el.className = ""; return; }
  const f = new Date(ACTUALIZADO);
  if (isNaN(f)) { el.textContent = ""; el.className = ""; return; }
  const horas = (Date.now() - f.getTime()) / 3600000;
  el.textContent = T("actualizado") + " " + f.toLocaleString(LOCALE(), {year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit"});
  const rel = relativo(ACTUALIZADO);
  if (rel) el.textContent += " (" + rel + ")";
  el.className = horas > 24 ? "viejo" : "";
  if (horas > 24) el.textContent += " — " + T("viejo");
}

function pintaNombres() {
  const caja = $("avisoNombres");
  if (!SIN_NOMBRE) { caja.hidden = true; return; }
  caja.hidden = false;
  $("avisoNombresTexto").textContent = SIN_NOMBRE === 1
    ? T("sinNombreUno") : T("sinNombre").replace("%n%", SIN_NOMBRE);
}

function exportaHistorial() {
  const campos = ["fecha", "evento", "appid", "nombre", "quien", "propio"];
  const lineas = [campos.join(",")];
  HISTORIAL_ACTUAL.forEach(h => {
    lineas.push([h.f, h.e, h.a || "", h.n, h.q || "", h.p ? "si" : "no"]
      .map(csvCampo).join(","));
  });
  const blob = new Blob(["\ufeff" + lineas.join("\r\n") + "\r\n"],
                        {type: "text/csv;charset=utf-8"});
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "historial-" + new Date().toISOString().slice(0, 10) + ".csv";
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function exportaHistorialJson() {
  const datos = HISTORIAL_ACTUAL.map(h => ({
    fecha: h.f,
    evento: h.e,
    appid: h.a ? Number(h.a) : null,
    nombre: h.n,
    quien: h.q || "",
    propio: !!h.p
  }));
  descarga(new Blob([JSON.stringify(datos, null, 2)], {type: "application/json"}),
           "historial-" + new Date().toISOString().slice(0, 10) + ".json");
}

function guardaAjustesFichero() {
  const datos = {
    version: 1,
    tema: TEMA,
    idioma: IDIOMA,
    favoritos: [...FAVORITOS],
    ocultos: [...OCULTOS],
    notas: NOTAS,
    alias: ALIAS,
    filtros: JSON.parse(localStorage.getItem(CLAVE_FILTROS) || "{}"),
    compacto: COMPACTO
  };
  if (!$("cadaCaja").hidden) datos.cada = Number($("cada").value) || 0;
  const blob = new Blob([JSON.stringify(datos, null, 2)], {type: "application/json"});
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "steam-families-ajustes-" + new Date().toISOString().slice(0, 10) + ".json";
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function cargaCada() {
  if (location.protocol !== "http:" && location.protocol !== "https:") return;
  try {
    const r = await fetch("/api/ajustes");
    if (!r.ok) return;
    const d = await r.json();
    const valor = Number(d.cada) || 0;
    const opciones = [...$("cada").options].map(o => Number(o.value));
    let elegida = opciones[0];
    opciones.forEach(o => {
      if (Math.abs(o - valor) < Math.abs(elegida - valor)) elegida = o;
    });
    $("cada").value = String(elegida);
    $("cadaCaja").hidden = false;
  } catch (e) {}
}

async function guardaCada() {
  const estado = $("cadaEstado");
  try {
    const r = await fetch("/api/ajustes", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({cada: Number($("cada").value)})
    });
    estado.textContent = r.ok ? T("cadaGuardado") : T("cadaError");
  } catch (e) {
    estado.textContent = T("cadaError");
  }
  setTimeout(() => { estado.textContent = ""; }, 2500);
}

async function cargaAjustesFichero(fichero) {
  try {
    const d = JSON.parse(await fichero.text());
    if (!d || typeof d !== "object") throw new Error("no es un objeto");
    if (Array.isArray(d.favoritos)) FAVORITOS = new Set(d.favoritos.map(String));
    if (Array.isArray(d.ocultos)) OCULTOS = new Set(d.ocultos.map(String));
    if (d.notas && typeof d.notas === "object" && !Array.isArray(d.notas)) {
      const limpias = {};
      Object.entries(d.notas).forEach(([clave, texto]) => {
        if (typeof texto === "string" && texto.trim()) {
          limpias[String(clave)] = texto.trim().slice(0, 500);
        }
      });
      NOTAS = limpias;
    }
    if (d.alias && typeof d.alias === "object" && !Array.isArray(d.alias)) {
      const limpios = {};
      Object.entries(d.alias).forEach(([h, nombre]) => {
        if (typeof nombre === "string" && nombre.trim()) {
          limpios[String(h)] = nombre.trim().slice(0, 40);
        }
      });
      ALIAS = limpios;
    }
    guardaLista(CLAVE_FAV, FAVORITOS);
    guardaLista(CLAVE_OCULTOS, OCULTOS);
    guardaNotas();
    guardaAlias();
    if (d.tema === "claro" || d.tema === "oscuro") {
      TEMA = d.tema;
      try { localStorage.setItem(CLAVE_TEMA, TEMA); } catch (e) {}
    }
    if (d.idioma === "es" || d.idioma === "en") {
      IDIOMA = d.idioma;
      try { localStorage.setItem("sf-idioma", IDIOMA); } catch (e) {}
    }
    if (d.filtros && typeof d.filtros === "object") {
      try { localStorage.setItem(CLAVE_FILTROS, JSON.stringify(d.filtros)); } catch (e) {}
    }
    if (typeof d.compacto === "boolean") {
      COMPACTO = d.compacto;
      try { localStorage.setItem(CLAVE_COMPACTO, COMPACTO ? "1" : "0"); } catch (e) {}
    }
    if (typeof d.cada === "number" && !$("cadaCaja").hidden &&
        [...$("cada").options].some(o => Number(o.value) === d.cada)) {
      $("cada").value = String(d.cada);
      await guardaCada();
    }
    pintaDuenos();
    cargaFiltros();
    aplicaIdioma();
    aplicaCompacto();
  } catch (e) {
    alert(T("ajustesMal"));
  }
}

function csvCampo(valor) {
  const s = String(valor == null ? "" : valor);
  return /[",\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
}

function descarga(blob, nombre) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = nombre;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function exportaCsv() {
  const campos = ["appid", "name", "source", "playable", "exclude_reason",
                  "playtime_minutes", "acquired", "last_played", "store_url"];
  const lineas = [campos.join(",")];
  LISTA_ACTUAL.forEach(d => {
    lineas.push([
      d.a, d.n, d.s, d.p ? "True" : "False", d.e || "", d.m,
      d.q || "", d.u || "", "https://store.steampowered.com/app/" + d.a
    ].map(csvCampo).join(","));
  });
  const blob = new Blob(["\ufeff" + lineas.join("\r\n") + "\r\n"],
                        {type: "text/csv;charset=utf-8"});
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "steam-families-" + new Date().toISOString().slice(0, 10) + ".csv";
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function exportaJson() {
  const datos = LISTA_ACTUAL.map(d => ({
    appid: Number(d.a),
    name: d.n,
    owner: duenoDe(d),
    source: d.s,
    playable: !!d.p,
    exclude_reason: d.e || "",
    playtime_minutes: d.m,
    acquired: d.q || "",
    last_played: d.u || "",
    note: NOTAS[d.a] || "",
    favorite: FAVORITOS.has(d.a),
    hidden: OCULTOS.has(d.a),
    store_url: "https://store.steampowered.com/app/" + d.a
  }));
  const blob = new Blob([JSON.stringify(datos, null, 2)], {type: "application/json"});
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "steam-families-" + new Date().toISOString().slice(0, 10) + ".json";
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function pintaMeses() {
  const hoy = new Date();
  const meses = [];
  for (let i = 11; i >= 0; i--) {
    const f = new Date(hoy.getFullYear(), hoy.getMonth() - i, 1);
    meses.push({
      clave: f.getFullYear() + "-" + String(f.getMonth() + 1).padStart(2, "0"),
      fecha: f, n: 0
    });
  }
  const indice = new Map(meses.map((m, i) => [m.clave, i]));
  DATOS.forEach(d => {
    if (!d.q) return;
    const i = indice.get(d.q.slice(0, 7));
    if (i !== undefined) meses[i].n += 1;
  });
  const max = Math.max(1, ...meses.map(m => m.n));
  const caja = document.createElement("div");
  caja.className = "meses";
  meses.forEach(m => {
    const nombreMes = m.fecha.toLocaleDateString(LOCALE(), {month: "short"});
    const item = document.createElement("div");
    item.className = "mes";
    item.tabIndex = 0;
    item.dataset.clave = m.clave;
    const etiqueta = nombreMes + " " + m.fecha.getFullYear() + ": " + m.n + " " +
      T("juegos") + " · " + T("pulsaFiltrar");
    item.setAttribute("aria-label", etiqueta);
    item.title = etiqueta;
    item.addEventListener("click", () => filtraPorMes(m.clave));
    item.addEventListener("keydown", e => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        filtraPorMes(m.clave);
      }
    });
    const col = document.createElement("div");
    col.className = "col";
    const num = document.createElement("span");
    num.className = "num";
    num.textContent = m.n;
    const barra = document.createElement("div");
    barra.className = "barra";
    barra.style.height = Math.round((m.n / max) * 100) + "%";
    col.append(num, barra);
    const et = document.createElement("span");
    et.className = "et";
    et.textContent = nombreMes;
    item.append(col, et);
    caja.appendChild(item);
  });
  $("mesesTabla").replaceChildren(caja);
}

function pintaMiembros() {
  const acumulado = new Map();
  DATOS.forEach(d => (d.o || []).forEach(h => {
    const m = acumulado.get(h) || {j: 0, p: 0, m: 0};
    m.j += 1;
    if (d.p) m.p += 1;
    m.m += d.m;
    acumulado.set(h, m);
  }));
  const filas = [...acumulado.entries()].map(([h, m]) => {
    return {h, nombre: nombreMiembro(h), j: m.j, p: m.p, m: m.m};
  });
  const campo = ORDEN_MIEMBROS.campo;
  const signo = ORDEN_MIEMBROS.dir === "asc" ? 1 : -1;
  filas.sort((a, b) => {
    if (campo === "nombre") {
      return compara(a.nombre, b.nombre) * signo || b.j - a.j;
    }
    return (a[campo] - b[campo]) * signo || compara(a.nombre, b.nombre);
  });
  MIEMBROS_ACTUAL = filas;
  const maxHoras = Math.max(1, ...filas.map(f => f.m));

  const tabla = document.createElement("table");
  const thead = document.createElement("thead");
  const fila = document.createElement("tr");
  [["nombre", T("miembro")], ["j", T("juegos")], ["p", T("jugablesHeader")],
   ["m", T("horasHeader")]].forEach(([clave, texto]) => {
    const th = document.createElement("th");
    th.textContent = texto;
    th.dataset.campoMiembro = clave;
    th.tabIndex = 0;
    th.setAttribute("aria-sort", ORDEN_MIEMBROS.campo === clave
      ? (ORDEN_MIEMBROS.dir === "asc" ? "ascending" : "descending") : "none");
    if (ORDEN_MIEMBROS.campo === clave) {
      const flecha = document.createElement("span");
      flecha.className = "flecha";
      flecha.textContent = ORDEN_MIEMBROS.dir === "asc" ? "▲" : "▼";
      th.appendChild(flecha);
    }
    const alterna = () => {
      if (ORDEN_MIEMBROS.campo === clave) {
        ORDEN_MIEMBROS.dir = ORDEN_MIEMBROS.dir === "asc" ? "desc" : "asc";
      } else {
        ORDEN_MIEMBROS = {campo: clave, dir: clave === "nombre" ? "asc" : "desc"};
      }
      pintaMiembros();
    };
    th.addEventListener("click", alterna);
    th.addEventListener("keydown", e => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        alterna();
      }
    });
    fila.appendChild(th);
  });
  thead.appendChild(fila);

  const tbody = document.createElement("tbody");
  filas.forEach(f => {
    const tr = document.createElement("tr");
    const nombre = document.createElement("td");
    const boton = document.createElement("button");
    boton.type = "button";
    boton.className = "enlace";
    boton.textContent = f.nombre;
    boton.title = T("filtrarPor") + " " + f.nombre;
    boton.addEventListener("click", () => filtraPorDueno(f.h));
    nombre.appendChild(boton);
    const editar = document.createElement("button");
    editar.type = "button";
    editar.className = "icono";
    editar.dataset.alias = f.h;
    editar.textContent = "✎";
    editar.title = T("aliasEditar");
    editar.setAttribute("aria-label", T("aliasEditar") + " " + f.nombre);
    editar.addEventListener("click", () => editaAlias(f.h, f.nombre));
    nombre.appendChild(editar);
    const juegos = document.createElement("td");
    juegos.className = "der";
    juegos.textContent = numero(f.j);
    const jugables = document.createElement("td");
    jugables.className = "der";
    jugables.textContent = numero(f.p);
    const tiempo = document.createElement("td");
    tiempo.className = "der";
    tiempo.textContent = f.m > 0 ? horas(f.m) + " h" : "";
    const barra = document.createElement("div");
    barra.className = "mini";
    barra.style.width = Math.round((f.m / maxHoras) * 100) + "%";
    barra.title = f.m > 0 ? horas(f.m) + " h" : "";
    tiempo.appendChild(barra);
    tr.append(nombre, juegos, jugables, tiempo);
    tbody.appendChild(tr);
  });
  const total = filas.reduce((a, f) => ({j: a.j + f.j, p: a.p + f.p, m: a.m + f.m}),
                             {j: 0, p: 0, m: 0});
  const tfoot = document.createElement("tfoot");
  const trTotal = document.createElement("tr");
  const cNombre = document.createElement("td");
  cNombre.textContent = T("total");
  const cJuegos = document.createElement("td");
  cJuegos.className = "der";
  cJuegos.textContent = numero(total.j);
  const cJugables = document.createElement("td");
  cJugables.className = "der";
  cJugables.textContent = numero(total.p);
  const cHoras = document.createElement("td");
  cHoras.className = "der";
  cHoras.textContent = total.m > 0 ? horas(total.m) + " h" : "";
  trTotal.append(cNombre, cJuegos, cJugables, cHoras);
  tfoot.appendChild(trTotal);
  tabla.append(thead, tbody, tfoot);
  $("miembrosTabla").replaceChildren(tabla);
}

function filtraPorDueno(h) {
  const sel = $("duenoFiltro");
  if (![...sel.options].some(o => o.value === h)) return;
  sel.value = h;
  pinta();
  window.scrollTo({top: 0, behavior: "smooth"});
}

function filtraPorMes(clave) {
  $("q").value = "mes:" + clave;
  pinta();
  const tabla = document.querySelector("table");
  if (tabla) tabla.scrollIntoView({block: "start", behavior: "smooth"});
}

function editaNota(appid, nombre) {
  const actual = NOTAS[appid] || "";
  const texto = window.prompt(
    T("notaPrompt") + " " + nombre + " (" + T("notaAyuda") + ")", actual);
  if (texto === null) return;
  const limpio = texto.trim().slice(0, 500);
  if (limpio) NOTAS[appid] = limpio; else delete NOTAS[appid];
  guardaNotas();
  preparaBusqueda();
  pintaStats();
  pinta();
}

function editaAlias(h, nombreActual) {
  const texto = window.prompt(
    T("aliasPrompt") + " " + nombreActual + " (" + T("aliasAyuda") + ")",
    ALIAS[h] || "");
  if (texto === null) return;
  const limpio = texto.trim().slice(0, 40);
  if (limpio) ALIAS[h] = limpio; else delete ALIAS[h];
  guardaAlias();
  preparaBusqueda();
  pintaDuenos();
  pintaMiembros();
  pintaTop();
  pinta();
}

function pintaTop() {
  const filas = DATOS.filter(d => d.m > 0)
    .sort((a, b) => b.m - a.m || compara(a.n, b.n))
    .slice(0, 10);
  $("topCaja").hidden = filas.length === 0;
  if (!filas.length) {
    $("topTabla").replaceChildren();
    return;
  }
  const max = Math.max(1, ...filas.map(d => d.m));
  const tabla = document.createElement("table");
  const thead = document.createElement("thead");
  const fila = document.createElement("tr");
  [T("juego"), T("dueno"), T("horasHeader")].forEach(texto => {
    const th = document.createElement("th");
    th.textContent = texto;
    fila.appendChild(th);
  });
  thead.appendChild(fila);
  const tbody = document.createElement("tbody");
  filas.forEach(d => {
    const tr = document.createElement("tr");
    const nombre = document.createElement("td");
    const a = document.createElement("a");
    a.href = "https://store.steampowered.com/app/" + d.a;
    a.target = "_blank";
    a.rel = "noopener";
    a.textContent = d.n;
    a.title = d.n;
    nombre.appendChild(a);
    const dueno = document.createElement("td");
    dueno.textContent = duenoDe(d);
    const tiempo = document.createElement("td");
    tiempo.className = "der";
    tiempo.textContent = horas(d.m) + " h";
    const barra = document.createElement("div");
    barra.className = "mini";
    barra.style.width = Math.round((d.m / max) * 100) + "%";
    tiempo.appendChild(barra);
    tr.append(nombre, dueno, tiempo);
    tbody.appendChild(tr);
  });
  tabla.append(thead, tbody);
  $("topTabla").replaceChildren(tabla);
}

async function copiaTexto(texto, boton, clave) {
  let ok = false;
  try {
    await navigator.clipboard.writeText(texto);
    ok = true;
  } catch (e) {
    const ta = document.createElement("textarea");
    ta.value = texto;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try { ok = document.execCommand("copy"); } catch (e2) { ok = false; }
    ta.remove();
  }
  if (!ok) return;
  boton.textContent = T("copiado");
  setTimeout(() => { boton.textContent = T(clave); }, 1500);
}

async function copiaResumen() {
  const texto = $("resumen").textContent + ". " + $("stats").textContent.trim();
  await copiaTexto(texto, $("copiarResumen"), "copiarResumen");
}

async function copiaEnlace() {
  guardaHash();
  await copiaTexto(location.href, $("copiarEnlace"), "copiarEnlace");
}

async function copiaNombres() {
  await copiaTexto(LISTA_ACTUAL.map(d => d.n).join("\n"),
                   $("copiarNombres"), "copiarNombres");
}

function exportaMiembros() {
  const lineas = ["miembro,juegos,jugables,horas"];
  MIEMBROS_ACTUAL.forEach(f => {
    lineas.push([f.nombre, f.j, f.p, (f.m / 60).toFixed(1)].map(csvCampo).join(","));
  });
  descarga(new Blob(["\ufeff" + lineas.join("\r\n") + "\r\n"],
                    {type: "text/csv;charset=utf-8"}),
           "miembros-" + new Date().toISOString().slice(0, 10) + ".csv");
}

function tipoHistorial(h) {
  return h.e === "nuevo" ? T("nuevo") : (h.e === "fuera" ? T("fuera") : T("otroDueno"));
}

function quienHistorial(h) {
  return h.q || (h.p ? T("tu") : T("otroMiembro"));
}

function pintaHistorial() {
  const caja = $("historialCaja");
  if (caja.hidden) return;
  const q = plano($("hq").value.trim());
  const tipo = $("hecho").value;
  const desde = $("hdesde").value;
  const hasta = $("hhasta").value;
  const lista = HISTORIAL.filter(h => {
    if (q && !(plano(h.n).includes(q) || plano(h.q || "").includes(q))) return false;
    if (tipo !== "todo" && h.e !== tipo) return false;
    const dia = (h.f || "").slice(0, 10);
    if (desde && dia < desde) return false;
    if (hasta && dia > hasta) return false;
    return true;
  });
  const campo = ORDEN_HISTORIAL.campo;
  const signo = ORDEN_HISTORIAL.dir === "asc" ? 1 : -1;
  lista.sort((a, b) => {
    let x, y;
    if (campo === "n") { x = a.n || ""; y = b.n || ""; }
    else if (campo === "e") { x = tipoHistorial(a); y = tipoHistorial(b); }
    else if (campo === "q") { x = quienHistorial(a); y = quienHistorial(b); }
    else { x = a.f || ""; y = b.f || ""; }
    const orden = compara(String(x), String(y)) * signo;
    return orden || String(b.f || "").localeCompare(String(a.f || ""));
  });
  HISTORIAL_ACTUAL = lista;

  const cuenta = document.createElement("p");
  cuenta.className = "dim";
  cuenta.style.cssText = "margin:0 0 8px;font-size:12px";
  cuenta.textContent = T("historialCuenta")
    .replace("%n%", lista.length).replace("%m%", HISTORIAL.length);

  const tabla = document.createElement("table");
  const thead = document.createElement("thead");
  const fila = document.createElement("tr");
  [["f", T("fecha")], ["n", T("juego")], ["e", T("que")], ["q", T("quien")]]
    .forEach(([clave, texto]) => {
      const th = document.createElement("th");
      th.textContent = texto;
      th.dataset.campoHistorial = clave;
      th.tabIndex = 0;
      th.setAttribute("aria-sort", ORDEN_HISTORIAL.campo === clave
        ? (ORDEN_HISTORIAL.dir === "asc" ? "ascending" : "descending") : "none");
      if (ORDEN_HISTORIAL.campo === clave) {
        const flecha = document.createElement("span");
        flecha.className = "flecha";
        flecha.textContent = ORDEN_HISTORIAL.dir === "asc" ? "▲" : "▼";
        th.appendChild(flecha);
      }
      const alterna = () => {
        if (ORDEN_HISTORIAL.campo === clave) {
          ORDEN_HISTORIAL.dir = ORDEN_HISTORIAL.dir === "asc" ? "desc" : "asc";
        } else {
          ORDEN_HISTORIAL = {campo: clave, dir: clave === "f" ? "desc" : "asc"};
        }
        HISTORIAL_VISIBLE = 100;
        pintaHistorial();
      };
      th.addEventListener("click", alterna);
      th.addEventListener("keydown", e => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          alterna();
        }
      });
      fila.appendChild(th);
    });
  thead.appendChild(fila);

  const tbody = document.createElement("tbody");
  lista.slice(0, HISTORIAL_VISIBLE).forEach(h => {
    const tr = document.createElement("tr");
    const f = document.createElement("td");
    f.className = "dim";
    f.textContent = fechaHora(h.f);
    const juego = document.createElement("td");
    juego.textContent = h.n;
    const que = document.createElement("td");
    que.className = h.e === "nuevo" ? "si" : "no";
    que.textContent = tipoHistorial(h);
    const quien = document.createElement("td");
    quien.className = "quien";
    quien.textContent = quienHistorial(h);
    tr.append(f, juego, que, quien);
    tbody.appendChild(tr);
  });
  if (!HISTORIAL.length || !lista.length) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 4;
    td.className = "dim";
    td.textContent = HISTORIAL.length ? T("historialSinFiltros") : T("historialVacio");
    tr.appendChild(td);
    tbody.appendChild(tr);
  }
  tabla.append(thead, tbody);
  const piezas = [cuenta, tabla];
  if (lista.length > HISTORIAL_VISIBLE) {
    const mas = document.createElement("button");
    mas.type = "button";
    mas.id = "historialMas";
    mas.className = "sec";
    mas.style.marginTop = "10px";
    mas.textContent = T("mostrarMas") + " (" + (lista.length - HISTORIAL_VISIBLE) + ")";
    mas.addEventListener("click", () => {
      HISTORIAL_VISIBLE += 100;
      pintaHistorial();
    });
    piezas.push(mas);
  }
  $("historialTabla").replaceChildren(...piezas);
}

function aplicaIdioma() {
  document.documentElement.lang = IDIOMA;
  document.title = T("titulo");
  document.querySelectorAll("[data-t]").forEach(el => { el.textContent = T(el.dataset.t); });
  document.querySelectorAll("[data-tp]").forEach(el => { el.placeholder = T(el.dataset.tp); });
  document.querySelectorAll("[data-ta]").forEach(el => { el.setAttribute("aria-label", T(el.dataset.ta)); });
  document.querySelectorAll("[data-idioma]").forEach(b => {
    b.setAttribute("aria-pressed", String(b.dataset.idioma === IDIOMA));
  });
  pintaStats();
  pintaAviso();
  pintaTitulo();
  pintaFuera();
  pintaActualizado();
  pintaNombres();
  pintaMeses();
  pintaMiembros();
  pintaTop();
  pintaHistorial();
  aplicaTema();
  pintaDuenos();
  preparaBusqueda();
  pinta();
}

document.querySelectorAll("[data-idioma]").forEach(b => b.addEventListener("click", () => {
  IDIOMA = b.dataset.idioma;
  try { localStorage.setItem("sf-idioma", IDIOMA); } catch (e) {}
  aplicaIdioma();
}));
$("tema").addEventListener("click", () => {
  TEMA = TEMA === "claro" ? "oscuro" : "claro";
  TEMA_MANUAL = true;
  try { localStorage.setItem(CLAVE_TEMA, TEMA); } catch (e) {}
  aplicaTema();
});
if (window.matchMedia) {
  const consultaTema = matchMedia("(prefers-color-scheme: light)");
  const cambiaTema = e => {
    if (TEMA_MANUAL) return;
    TEMA = e.matches ? "claro" : "oscuro";
    aplicaTema();
  };
  if (consultaTema.addEventListener) consultaTema.addEventListener("change", cambiaTema);
  else if (consultaTema.addListener) consultaTema.addListener(cambiaTema);
}

["origen", "duenoFiltro", "estado", "antiguedad", "soloNuevos", "soloFav", "verOcultos"].forEach(id => $(id).addEventListener("input", pinta));
$("orden").addEventListener("input", () => {
  ORDEN_CABECERA = null;
  pinta();
});
document.querySelectorAll("thead th[data-campo]").forEach(th => {
  const ordenar = () => {
    const campo = th.dataset.campo;
    if (ORDEN_CABECERA && ORDEN_CABECERA.campo === campo) {
      ORDEN_CABECERA.dir = ORDEN_CABECERA.dir === "asc" ? "desc" : "asc";
    } else {
      ORDEN_CABECERA = {campo, dir: ["m", "q", "u"].includes(campo) ? "desc" : "asc"};
    }
    pinta();
  };
  th.addEventListener("click", ordenar);
  th.addEventListener("keydown", e => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      ordenar();
    }
  });
});
let esperaPinta = null;
$("q").addEventListener("input", () => {
  clearTimeout(esperaPinta);
  esperaPinta = setTimeout(pinta, 120);
});
document.addEventListener("keydown", e => {
  const etiqueta = (e.target.tagName || "").toLowerCase();
  if (e.key === "/" && !["input", "select", "textarea"].includes(etiqueta)) {
    e.preventDefault();
    $("q").focus();
    $("q").select();
  } else if (e.key === "Escape" && e.target.id === "q") {
    $("q").value = "";
    clearTimeout(esperaPinta);
    pinta();
  } else if (e.key === "?" && !["input", "select", "textarea"].includes(etiqueta)) {
    e.preventDefault();
    const ayuda = $("ayuda");
    ayuda.open = !ayuda.open;
    if (ayuda.open) ayuda.scrollIntoView({block: "nearest", behavior: "smooth"});
  }
});
$("verNuevos").addEventListener("click", () => {
  $("soloNuevos").checked = !$("soloNuevos").checked;
  pinta();
});
$("presetCompras").addEventListener("click", () => {
  $("q").value = "";
  $("origen").value = "family";
  $("estado").value = "todo";
  $("antiguedad").value = "90";
  $("orden").value = "anadido";
  $("soloNuevos").checked = false;
  ORDEN_CABECERA = null;
  pinta();
});
$("limpiar").addEventListener("click", () => {
  $("q").value = "";
  $("origen").value = "todo";
  $("duenoFiltro").value = "todo";
  $("estado").value = "todo";
  $("antiguedad").value = "todo";
  $("orden").value = "anadido";
  $("soloNuevos").checked = false;
  $("soloFav").checked = false;
  $("verOcultos").checked = false;
  ORDEN_CABECERA = null;
  try { localStorage.removeItem(CLAVE_FILTROS); } catch (e) {}
  pinta();
});
$("verHistorial").addEventListener("click", () => {
  const caja = $("historialCaja");
  caja.hidden = !caja.hidden;
  try { localStorage.setItem(CLAVE_HISTORIAL, caja.hidden ? "0" : "1"); } catch (e) {}
  pintaHistorial();
});
$("exportar").addEventListener("click", exportaCsv);
$("exportarJson").addEventListener("click", exportaJson);
$("sorprende").addEventListener("click", sorprende);
$("copiarEnlace").addEventListener("click", copiaEnlace);
$("copiarNombres").addEventListener("click", copiaNombres);
$("imprimir").addEventListener("click", () => window.print());
$("detenerPanel").addEventListener("click", detenerPanel);
$("exportarMiembros").addEventListener("click", exportaMiembros);
$("copiarResumen").addEventListener("click", copiaResumen);
$("compacto").addEventListener("change", () => {
  COMPACTO = $("compacto").checked;
  try { localStorage.setItem(CLAVE_COMPACTO, COMPACTO ? "1" : "0"); } catch (e) {}
  aplicaCompacto();
});
$("exportarHistorial").addEventListener("click", exportaHistorial);
$("exportarHistorialJson").addEventListener("click", exportaHistorialJson);
$("cada").addEventListener("change", guardaCada);
$("guardarAjustes").addEventListener("click", guardaAjustesFichero);
$("cargarAjustes").addEventListener("click", () => $("ficheroAjustes").click());
$("ficheroAjustes").addEventListener("change", async e => {
  const fichero = e.target.files && e.target.files[0];
  if (fichero) await cargaAjustesFichero(fichero);
  e.target.value = "";
});
["hq", "hecho", "hdesde", "hhasta"].forEach(id => $(id).addEventListener("input", () => {
  HISTORIAL_VISIBLE = 100;
  guardaFiltrosHistorial();
  pintaHistorial();
}));
$("limpiarHistorial").addEventListener("click", () => {
  $("hq").value = "";
  $("hecho").value = "todo";
  $("hdesde").value = "";
  $("hhasta").value = "";
  HISTORIAL_VISIBLE = 100;
  try { localStorage.removeItem(CLAVE_HISTORIAL_FILTROS); } catch (e) {}
  pintaHistorial();
});
async function hayPanelNuevo() {
  if (location.protocol !== "http:" && location.protocol !== "https:") return false;
  try {
    const r = await fetch("/api/estado", {cache: "no-store"});
    if (!r.ok) return false;
    const d = await r.json();
    pintaToken(d.token);
    return !!(d.actualizado && ACTUALIZADO && d.actualizado !== ACTUALIZADO);
  } catch (e) {
    return false;
  }
}

function pintaToken(estado) {
  const caja = $("tokenAviso");
  if (!estado || (!estado.bloqueado && !estado.guardado) ||
      (!estado.bloqueado && !estado.caducado && estado.motivo !== "pronto")) {
    caja.hidden = true;
    $("tokenAvisoTexto").textContent = "";
    return;
  }
  caja.hidden = false;
  if (estado.bloqueado) {
    $("tokenAvisoTexto").textContent = T("tokenBloqueadoPanel");
  } else if (estado.caducado) {
    $("tokenAvisoTexto").textContent = estado.motivo === "invalido"
      ? T("tokenInvalidoPanel") : T("tokenCaducadoPanel");
  } else {
    $("tokenAvisoTexto").textContent = T("tokenCaducaProntoPanel")
      .replace("%n%", estado.horas > 0 ? estado.horas : 1);
  }
}

async function compruebaPanel() {
  if (await hayPanelNuevo()) location.reload();
}
setInterval(compruebaPanel, 120000);

async function detenerPanel(e) {
  e.preventDefault();
  try {
    await fetch("/api/detener", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: "{}"
    });
  } catch (x) {}
  document.body.innerHTML = '<div style="padding:40px"><h1>' + T("detenida") +
    '</h1><p class="sub">' + T("detenidaTexto") + '</p></div>';
}

if (location.protocol === "http:" || location.protocol === "https:") {
  $("detenerPanel").hidden = false;
}

pintaDuenos();
cargaFiltros();
cargaFiltrosHistorial();
aplicaHash();
try {
  if (localStorage.getItem(CLAVE_HISTORIAL) === "1") $("historialCaja").hidden = false;
} catch (e) {}
aplicaIdioma();
aplicaCompacto();
cargaCada();
compruebaPanel();
</script>
</body>
</html>
"""




# =====================  interfaz local  =====================


def exportar(datos, token, api_key="", include_free=False, include_non_games=False,
             con_nombres=True, con_historial=True, con_precios=True, aviso=None):
    """Descarga la biblioteca, escribe el CSV y calcula las novedades."""
    aviso = aviso or (lambda texto: None)
    aviso(tr("Consultando el grupo familiar…", "Checking the family group…"))
    ruta_snap = Path(datos) / "snapshot.json"

    previo = {}
    if Path(ruta_snap).exists():
        try:
            previo = json.loads(Path(ruta_snap).read_text(encoding="utf-8"))
            if not isinstance(previo, dict) or "juegos" not in previo:
                raise ValueError("formato inesperado")
        except Exception:
            previo = {}
            try:
                Path(ruta_snap).replace(Path(datos) / "snapshot.corrupto.json")
            except Exception:
                pass

    datos_nuevos = descargar(token, include_free, include_non_games, con_nombres, previo, api_key, aviso)
    aviso(tr(f"Biblioteca: {len(datos_nuevos['juegos'])} juegos",
             f"Library: {len(datos_nuevos['juegos'])} games"))
    try:
        escribir_csv(Path(datos) / "library.csv", datos_nuevos["csv"])
    except OSError as e:
        die(tr(f"no puedo escribir library.csv en {datos}: {e}",
               f"cannot write library.csv in {datos}: {e}"))

    juegos = datos_nuevos["juegos"]
    prestados = sum(1 for g in juegos if datos_nuevos["yo"] not in g["owners"])
    eventos, ahora = [], datetime.now().strftime("%Y-%m-%d %H:%M")

    if con_historial:
        if previo:
            eventos = comparar(previo, datos_nuevos["snapshot"], datos_nuevos["yo"], datos_nuevos["alias"])
            if eventos and con_precios:
                nuevos = [x for x in eventos if x["evento"] == "nuevo"][:25]
                for i, e in enumerate(nuevos, 1):
                    aviso(tr(f"Precios: {i}/{len(nuevos)}…", f"Prices: {i}/{len(nuevos)}…"))
                    gratis = es_gratis(e["appid"])
                    if gratis is not None:
                        e["gratis"] = gratis
                    if i < len(nuevos):
                        time.sleep(1.1)
        aviso(tr("Guardando…", "Saving…"))
        try:
            escribir_atomico(ruta_snap, json.dumps(datos_nuevos["snapshot"],
                                                   ensure_ascii=False, indent=1))
            escribir_atomico(Path(datos) / "novedades.json", json.dumps({
                "fecha": ahora, "eventos": eventos}, ensure_ascii=False, indent=1))
            escribir_atomico(Path(datos) / "novedades.txt", chivato(eventos, ahora))
            anotar_historial(Path(datos) / "historial.csv", eventos, ahora)
        except OSError as e:
            die(tr(f"no puedo escribir el historial en {datos}: {e}",
                   f"cannot write the history in {datos}: {e}"))

    return {
        "juegos": len(juegos),
        "prestados": prestados,
        "eventos": eventos,
        "grupo": datos_nuevos["grupo"],
        "primera": not previo,
    }


def leer_historial(datos, limite=2000):
    """Últimas novedades guardadas en historial.csv, para el panel."""
    ruta = Path(datos) / "historial.csv"
    if not ruta.exists():
        return []
    filas = []
    try:
        with ruta.open(encoding="utf-8-sig", newline="") as f:
            for fila in csv.DictReader(f):
                filas.append({
                    "f": fila.get("fecha", ""),
                    "e": fila.get("evento", ""),
                    "a": fila.get("appid", ""),
                    "n": fila.get("nombre", ""),
                    "q": fila.get("quien", ""),
                    "p": fila.get("propio", "") == "si",
                })
    except (OSError, csv.Error, UnicodeDecodeError):
        return []
    return filas[-limite:]


def generar_panel(datos):
    """Escribe panel.html, prestados.csv y prestados.txt. Devuelve el resumen."""
    datos = Path(datos)
    csv_path = datos / "library.csv"
    if not csv_path.exists():
        die(tr(f"no encuentro {csv_path}. Ejecuta antes la exportación",
               f"cannot find {csv_path}. Run the export first"))

    try:
        with csv_path.open(encoding="utf-8-sig", newline="") as f:
            filas = list(csv.DictReader(f))
    except OSError as e:
        die(tr(f"no puedo leer {csv_path}: {e}", f"cannot read {csv_path}: {e}"))
    except UnicodeDecodeError:
        die(tr(f"{csv_path} no parece un CSV en UTF-8. Bórralo y vuelve a exportar.",
               f"{csv_path} does not look like a UTF-8 CSV. Delete it and export again."))
    if not filas:
        die(tr(f"{csv_path} está vacío. Vuelve a exportar.",
               f"{csv_path} is empty. Export again."))
    for obligatoria in ("appid", "name", "source"):
        if obligatoria not in filas[0]:
            die(tr(f"{csv_path} no tiene la columna {obligatoria}. Vuelve a exportar.",
                   f"{csv_path} has no {obligatoria} column. Export again."))

    snap = leer_json(datos / "snapshot.json", {})
    alias = snap.get("nombres") or {}
    yo = snap.get("yo", "")
    por_appid = {str(k): v for k, v in (snap.get("juegos") or {}).items()}

    nov = leer_json(datos / "novedades.json", {})
    marca = {str(e["appid"]): e for e in nov.get("eventos", [])}

    def dueno(fila):
        j = por_appid.get(str(fila["appid"]))
        if not j:
            return ""
        otros = [alias.get(o, "") for o in j.get("o", []) if o != yo]
        otros = [o for o in otros if o]
        if not otros:
            return "tú" if yo in j.get("o", []) else ""
        return ", ".join(sorted(otros))

    juegos = []
    for r in filas:
        appid = str(r["appid"])
        e = marca.get(appid)
        try:
            minutos = int(float(r.get("playtime_minutes") or 0))
        except (TypeError, ValueError):
            minutos = 0
        juegos.append({
            "n": r["name"],
            "a": appid,
            "s": r["source"],
            "p": r["playable"] == "True",
            "e": r["exclude_reason"],
            "m": minutos,
            "u": r["last_played"],
            "d": dueno(r),
            "w": e["evento"] if e else "",
            "wf": nov.get("fecha", ""),
            "g": bool(e.get("gratis")) if e else False,
            "v": (por_appid.get(appid) or {}).get("v", ""),
            "q": r["acquired"],
            "o": (por_appid.get(appid) or {}).get("o", []),
        })

    prestados = [j for j in juegos if j["s"] == "family"]
    prestados.sort(key=lambda j: j["n"].lower())
    try:
        por_id = {str(r["appid"]): r for r in filas}
        escribir_csv(datos / "prestados.csv", [por_id[j["a"]] for j in prestados],
                     list(filas[0].keys()))
        jugables = sorted((j["n"] for j in prestados if j["p"]), key=str.lower)
        escribir_atomico(datos / "prestados.txt", "\n".join(jugables) + "\n")
    except OSError as e:
        die(tr(f"no puedo escribir los ficheros de prestados en {datos}: {e}",
               f"cannot write the shared files in {datos}: {e}"))

    blob = json.dumps(juegos, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html = PLANTILLA.replace("__FECHA_NOV__", json.dumps(nov.get("fecha", ""), ensure_ascii=False))
    html = html.replace("__LANG__", idioma())
    html = html.replace("__TITULO__", tr("Biblioteca familiar de Steam", "Steam family library"))
    html = html.replace("__HAY_NOV__", "true" if marca else "false")
    html = html.replace("__ACTUALIZADO__", json.dumps(snap.get("fecha", ""), ensure_ascii=False))
    sin_nombre = sum(1 for v in alias.values() if str(v).startswith("Miembro "))
    html = html.replace("__SIN_NOMBRE__", str(sin_nombre))
    html = html.replace("__VERSION__", VERSION)
    html = html.replace("__NOMBRES__", json.dumps(alias, ensure_ascii=False,
                                                 separators=(",", ":")).replace("</", "<\\/"))
    historial = json.dumps(leer_historial(datos), ensure_ascii=False,
                           separators=(",", ":")).replace("</", "<\\/")
    html = html.replace("__HISTORIAL__", historial)
    novedades = json.dumps(nov.get("eventos", []), ensure_ascii=False,
                           separators=(",", ":")).replace("</", "<\\/")
    html = html.replace("__NOVEDADES__", novedades)
    # Los datos van al final: si un nombre de juego coincide con un marcador, no se toca.
    html = html.replace("__DATOS__", blob)

    salida = datos / "panel.html"
    try:
        escribir_atomico(salida, html)
    except OSError as e:
        die(tr(f"no puedo escribir {salida}: {e}", f"cannot write {salida}: {e}"))

    return {"juegos": len(juegos), "prestados": len(prestados)}


def ejecutar(datos, token, api_key="", aviso=None):
    """Lo que hace el botón Actualizar: todo en el mismo proceso."""
    aviso = aviso or (lambda texto: None)
    try:
        resumen = exportar(datos, token, api_key, aviso=aviso)
        aviso(tr("Generando el panel…", "Building the dashboard…"))
        panel = generar_panel(datos)
    except SystemExit as e:
        return False, str(e)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    texto = (f"{resumen['juegos']} juegos, {resumen['prestados']} prestados, "
             f"{len(resumen['eventos'])} novedades\n"
             f"panel con {panel['juegos']} juegos")
    return True, texto


def leer_ajustes(datos):
    """Horas entre actualizaciones guardadas, o None si no hay nada válido."""
    try:
        guardado = json.loads((Path(datos) / "ajustes.json").read_text(encoding="utf-8"))
        cada = float(guardado.get("cada", 6))
    except (OSError, ValueError, TypeError):
        return None
    return max(0.0, min(168.0, cada))


def guardar_ajustes(datos, cada):
    try:
        escribir_atomico(Path(datos) / "ajustes.json",
                         json.dumps({"cada": cada}, ensure_ascii=False, indent=1))
        return True
    except OSError:
        return False


def actualizacion_periodica(datos, cada_segundos, dormir=None, ejecutar_fn=None):
    """Actualiza sola cada cierto tiempo mientras la interfaz está abierta.

    `cada_segundos` puede ser un número o una función sin argumentos, para que
    el intervalo se pueda cambiar desde el panel sin reiniciar.
    """
    dormir = dormir or time.sleep
    ejecutar_fn = ejecutar_fn or ejecutar
    while True:
        espera = cada_segundos() if callable(cada_segundos) else cada_segundos
        if not espera or espera <= 0:
            dormir(3600)
            continue
        dormir(espera)
        token = leer_token()
        if not token:
            continue
        if not CANDADO.acquire(blocking=False):
            continue
        try:
            progreso(tr("Actualización automática…", "Automatic update…"))
            ejecutar_fn(datos, token, leer_clave() or "", aviso=progreso)
        finally:
            parar_progreso()
            CANDADO.release()


PROHIBIDOS = set('"<>|*?')
CANDADO = threading.Lock()
FICHEROS = {
    "/panel.html": ("panel.html", "text/html; charset=utf-8"),
    "/library.csv": ("library.csv", "text/csv; charset=utf-8"),
    "/prestados.csv": ("prestados.csv", "text/csv; charset=utf-8"),
    "/prestados.txt": ("prestados.txt", "text/plain; charset=utf-8"),
    "/novedades.txt": ("novedades.txt", "text/plain; charset=utf-8"),
    "/historial.csv": ("historial.csv", "text/csv; charset=utf-8"),
}


class _BLOB(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(datos):
    buf = ctypes.create_string_buffer(datos, len(datos))
    return _BLOB(len(datos), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))


def _proteger(datos):  # pragma: no cover
    entrada = _blob(datos)
    salida = _BLOB()
    ok = ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(entrada), "steam-families", None, None, None, 0, ctypes.byref(salida))
    if not ok:
        raise OSError("CryptProtectData ha fallado")
    try:
        return ctypes.string_at(salida.pbData, salida.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(salida.pbData)


def _desproteger(datos):  # pragma: no cover
    entrada = _blob(datos)
    salida = _BLOB()
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(entrada), None, None, None, None, 0, ctypes.byref(salida))
    if not ok:
        raise OSError("CryptUnprotectData ha fallado")
    try:
        return ctypes.string_at(salida.pbData, salida.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(salida.pbData)


class _AUTH_INFO(ctypes.Structure):
    """BCRYPT_AUTHENTICATED_CIPHER_MODE_INFO: los datos de AES-GCM para la CNG."""
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("dwInfoVersion", ctypes.c_ulong),
        ("pbNonce", ctypes.POINTER(ctypes.c_ubyte)),
        ("cbNonce", ctypes.c_ulong),
        ("pbAuthData", ctypes.POINTER(ctypes.c_ubyte)),
        ("cbAuthData", ctypes.c_ulong),
        ("pbTag", ctypes.POINTER(ctypes.c_ubyte)),
        ("cbTag", ctypes.c_ulong),
        ("pbMacContext", ctypes.POINTER(ctypes.c_ubyte)),
        ("cbMacContext", ctypes.c_ulong),
        ("cbAAD", ctypes.c_ulong),
        ("cbData", ctypes.c_ulonglong),
        ("dwFlags", ctypes.c_ulong),
    ]


def _aes_gcm(clave, nonce, cifrado, etiqueta):  # pragma: no cover
    """AES-256-GCM con la CNG de Windows, sin dependencias externas."""
    bcrypt = ctypes.WinDLL("bcrypt")
    bcrypt.BCryptOpenAlgorithmProvider.restype = ctypes.c_long
    bcrypt.BCryptOpenAlgorithmProvider.argtypes = [
        ctypes.POINTER(ctypes.c_void_p), ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_ulong]
    bcrypt.BCryptSetProperty.restype = ctypes.c_long
    bcrypt.BCryptSetProperty.argtypes = [
        ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong]
    bcrypt.BCryptGenerateSymmetricKey.restype = ctypes.c_long
    bcrypt.BCryptGenerateSymmetricKey.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
        ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong]
    bcrypt.BCryptDecrypt.restype = ctypes.c_long
    bcrypt.BCryptDecrypt.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_AUTH_INFO),
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong), ctypes.c_ulong]
    bcrypt.BCryptDestroyKey.argtypes = [ctypes.c_void_p]
    bcrypt.BCryptDestroyKey.restype = ctypes.c_long
    bcrypt.BCryptCloseAlgorithmProvider.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    bcrypt.BCryptCloseAlgorithmProvider.restype = ctypes.c_long

    algoritmo = ctypes.c_void_p()
    if bcrypt.BCryptOpenAlgorithmProvider(
            ctypes.byref(algoritmo), "AES", None, 0) != 0:
        raise OSError("BCryptOpenAlgorithmProvider ha fallado")
    try:
        modo = ctypes.create_unicode_buffer("ChainingModeGCM")
        if bcrypt.BCryptSetProperty(algoritmo, "ChainingMode",
                                    ctypes.cast(modo, ctypes.c_void_p),
                                    ctypes.sizeof(modo), 0) != 0:
            raise OSError("BCryptSetProperty ha fallado")
        secreto = ctypes.create_string_buffer(clave, len(clave))
        llave = ctypes.c_void_p()
        if bcrypt.BCryptGenerateSymmetricKey(
                algoritmo, ctypes.byref(llave), None, 0,
                ctypes.cast(secreto, ctypes.c_void_p), len(clave), 0) != 0:
            raise OSError("BCryptGenerateSymmetricKey ha fallado")
        try:
            b_nonce = ctypes.create_string_buffer(nonce, len(nonce))
            b_etiqueta = ctypes.create_string_buffer(etiqueta, len(etiqueta))
            info = _AUTH_INFO()
            info.cbSize = ctypes.sizeof(_AUTH_INFO)
            info.dwInfoVersion = 1
            info.pbNonce = ctypes.cast(b_nonce, ctypes.POINTER(ctypes.c_ubyte))
            info.cbNonce = len(nonce)
            info.pbTag = ctypes.cast(b_etiqueta, ctypes.POINTER(ctypes.c_ubyte))
            info.cbTag = len(etiqueta)
            entrada = ctypes.create_string_buffer(cifrado, len(cifrado))
            salida = ctypes.create_string_buffer(len(cifrado))
            escrito = ctypes.c_ulong(0)
            estado = bcrypt.BCryptDecrypt(
                llave, ctypes.cast(entrada, ctypes.c_void_p), len(cifrado),
                ctypes.byref(info), None, 0, ctypes.cast(salida, ctypes.c_void_p),
                len(cifrado), ctypes.byref(escrito), 0)
            if estado != 0:
                raise OSError(f"BCryptDecrypt ha fallado ({estado})")
            return salida.raw[:escrito.value]
        finally:
            bcrypt.BCryptDestroyKey(llave)
    finally:
        bcrypt.BCryptCloseAlgorithmProvider(algoritmo, 0)


_DOMINIOS_STEAM = (
    "store.steampowered.com",
    "steamcommunity.com",
    "help.steampowered.com",
    "checkout.steampowered.com",
)

# Segundos que se espera a que Steam suelte el fichero al cerrarlo.
ESPERA_CIERRE = 40

# Margen para que Steam termine de apagarse antes de volver a abrirlo.
ESPERA_REAPERTURA = 2.5


def _juego_abierto():  # pragma: no cover
    """AppID que Steam tiene en ejecución ahora mismo, o 0."""
    if os.name != "nt":
        return 0
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as clave:
            valor, _ = winreg.QueryValueEx(clave, "RunningAppID")
        return int(valor)
    except Exception:
        return 0


def _steam_uri(uri):  # pragma: no cover
    """Le pide algo al cliente con un URI steam:// (solo Windows)."""
    if os.name != "nt":
        return False
    try:
        os.startfile(uri)
        return True
    except Exception:
        return False


def _ruta_steam():  # pragma: no cover
    """Ruta de steam.exe según el registro, o cadena vacía."""
    if os.name != "nt":
        return ""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as clave:
            valor, _ = winreg.QueryValueEx(clave, "SteamExe")
        return str(valor).replace("/", "\\")
    except Exception:
        return ""


def _abrir_steam():  # pragma: no cover
    """Abre Steam; con el cliente cerrado, el URI se pierde, así que va el exe."""
    ruta = _ruta_steam()
    if ruta and os.path.isfile(ruta):
        try:
            subprocess.Popen([ruta], close_fds=True)
            return True
        except Exception:
            pass
    return _steam_uri("steam://open/main")


def _rutas_cache():  # pragma: no cover
    """Carpetas del navegador interno del cliente de Steam (solo Windows)."""
    if os.name != "nt":
        return []
    rutas = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        rutas.append(Path(local) / "Steam" / "htmlcache")
    for variable in ("ProgramFiles(x86)", "ProgramFiles"):
        base = os.environ.get(variable)
        if base:
            rutas.append(Path(base) / "Steam" / "config" / "htmlcache")
    return [r for r in rutas if (r / "Local State").is_file()]


def _clave_cookies(carpeta):  # pragma: no cover
    """Clave AES de las cookies de Chromium, guardada con DPAPI en Local State."""
    datos = json.loads((carpeta / "Local State").read_text(encoding="utf-8"))
    bruto = base64.b64decode(datos["os_crypt"]["encrypted_key"])
    if bruto[:5] != b"DPAPI":
        return None
    return _desproteger(bruto[5:])


def _cookies(carpeta, clave, dominios):  # pragma: no cover
    """Pares nombre/valor de las cookies de esos dominios, ya descifrados.

    `dominios` va en orden de preferencia: los pares salen en ese mismo orden.
    """
    if isinstance(dominios, str):
        dominios = (dominios,)
    origen = carpeta / "Default" / "Network" / "Cookies"
    if not origen.is_file():
        return []
    filas = []
    with tempfile.TemporaryDirectory() as tmp:
        copia = Path(tmp) / "Cookies"
        shutil.copy2(origen, copia)
        con = sqlite3.connect(str(copia))
        try:
            marcas = ",".join("?" * len(dominios))
            filas = con.execute(
                f"select host_key, name, encrypted_value from cookies"
                f" where host_key in ({marcas})",
                tuple(dominios)).fetchall()
        finally:
            con.close()
    orden = {dominio: i for i, dominio in enumerate(dominios)}
    filas.sort(key=lambda fila: orden.get(fila[0], len(orden)))
    salida = []
    for _, nombre, cifrado in filas:
        if cifrado[:3] not in (b"v10", b"v11") or len(cifrado) < 35:
            continue
        try:
            valor = _aes_gcm(clave, cifrado[3:15], cifrado[15:-16], cifrado[-16:])
            salida.append((nombre, valor.decode("utf-8")))
        except Exception:
            continue
    return salida


def token_del_cliente():  # pragma: no cover
    """Token de la sesión del cliente de Steam, leído de su caché local.

    El cliente guarda `steamLoginSecure` como `<steamid>||<jwt>`. Ese JWT es el
    mismo `webapi_token` que antes devolvía la página de la tienda, y sirve como
    `access_token` para la API. Solo Windows: las cookies están cifradas con
    DPAPI y AES-GCM.
    """
    if os.name != "nt":
        return None
    for carpeta in _rutas_cache():
        try:
            clave = _clave_cookies(carpeta)
            if not clave:
                continue
            for nombre, valor in _cookies(carpeta, clave, _DOMINIOS_STEAM):
                if nombre != "steamLoginSecure" or "||" not in valor:
                    continue
                token = valor.split("||", 1)[1].strip()
                if token and not token_caducado(token):
                    return token
        except Exception:
            continue
    return None


def ruta_token():
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if not base:
            return None
        return Path(base) / "SteamFamilies" / "token.bin"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "steam-families" / "token.bin"


def caducidad_token(token):
    """Momento de caducidad del JWT (epoch), o None si no se puede leer."""
    try:
        parte = token.split(".")[1]
        parte += "=" * (-len(parte) % 4)
        datos = json.loads(base64.urlsafe_b64decode(parte))
        exp = datos.get("exp")
        return float(exp) if exp else None
    except Exception:
        return None


def caduca_token(token):
    """Fecha de caducidad legible del JWT, o cadena vacia si no se puede leer."""
    exp = caducidad_token(token)
    if exp:
        return datetime.fromtimestamp(exp, tz=timezone.utc).astimezone().strftime("%d/%m/%Y %H:%M")
    return ""


def token_caducado(token):
    exp = caducidad_token(token)
    return exp is None or datetime.now(tz=timezone.utc).timestamp() > exp


def _cookies_bloqueadas():
    """True si Steam tiene su base de cookies abierta y no deja leerla.

    Mientras el cliente está abierto, CEF abre el fichero sin compartirlo, así
    que ningún otro proceso puede leerlo. Al cerrarlo queda libre.
    """
    if os.name != "nt":
        return False
    for carpeta in _rutas_cache():
        origen = carpeta / "Default" / "Network" / "Cookies"
        if not origen.is_file():
            continue
        try:
            with open(origen, "rb") as f:
                f.read(1)
        except OSError:
            return True
    return False


def estado_token():
    """Estado no secreto del token en uso, para guiar la renovación."""
    ruta = ruta_token()
    token = _leer_secreto(ruta)
    origen = "guardado"
    valido = bool(token) and not token_caducado(token)
    if not valido:
        fresco = token_del_cliente()
        if fresco:
            token, origen, valido = fresco, "cliente", True
    bloqueado = not valido and _cookies_bloqueadas()
    cerrar = os.name == "nt"
    if not token:
        if ruta is not None and ruta.exists():
            return {"guardado": True, "caduca": "", "caducado": True,
                    "horas": 0, "motivo": "invalido", "origen": "guardado",
                    "bloqueado": bloqueado, "cerrar_steam": cerrar}
        return {"guardado": False, "caduca": "", "caducado": False,
                "horas": 0, "motivo": "bloqueado" if bloqueado else "ausente",
                "origen": "", "bloqueado": bloqueado, "cerrar_steam": cerrar}
    exp = caducidad_token(token)
    if exp is None:
        return {"guardado": True, "caduca": "", "caducado": True,
                "horas": 0, "motivo": "invalido", "origen": origen,
                "bloqueado": bloqueado, "cerrar_steam": cerrar}
    restante = exp - datetime.now(tz=timezone.utc).timestamp()
    caducado = restante <= 0
    horas = max(0, int(restante // 3600))
    motivo = "caducado" if caducado else ("pronto" if restante < 2 * 3600 else "ok")
    return {"guardado": True, "caduca": caduca_token(token), "caducado": caducado,
            "horas": horas, "motivo": motivo, "origen": origen,
            "bloqueado": bloqueado, "cerrar_steam": cerrar}


def _guardar_secreto(ruta, texto):
    """Windows: cifrado con DPAPI. Linux y macOS: fichero con permisos 600."""
    if ruta is None:
        return False
    try:
        ruta.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            ruta.write_bytes(_proteger(texto.encode("utf-8")))
        else:
            ruta.write_text(texto, encoding="utf-8")
            os.chmod(ruta, 0o600)
        return True
    except Exception:
        return False


def _leer_secreto(ruta):
    if ruta is None or not ruta.exists():
        return None
    try:
        if os.name == "nt":
            return _desproteger(ruta.read_bytes()).decode("utf-8").strip()
        return ruta.read_text(encoding="utf-8").strip()
    except Exception:
        return None


def _olvidar_secreto(ruta):
    try:
        if ruta and ruta.exists():
            ruta.unlink()
    except OSError:
        pass


def guardar_token(token):
    """Windows: cifrado con DPAPI. Linux y macOS: fichero con permisos 600."""
    return _guardar_secreto(ruta_token(), token)


def leer_token():
    """Token válido: el guardado o, si ha caducado, el de la sesión del cliente.

    Leer la caché del cliente no guarda nada: el token solo se persiste desde
    la interfaz, cuando la casilla «recordar» está marcada.
    """
    token = _leer_secreto(ruta_token())
    if token and not token_caducado(token):
        return token
    return token_del_cliente()


def olvidar_token():
    _olvidar_secreto(ruta_token())


def ruta_clave():
    """Misma carpeta que el token, fichero aparte."""
    ruta = ruta_token()
    return None if ruta is None else ruta.with_name("apikey.bin")


def guardar_clave(clave):
    return _guardar_secreto(ruta_clave(), clave)


def leer_clave():
    return _leer_secreto(ruta_clave())


# ---------- codificador de QR (sin dependencias) ----------

def qr_matriz(texto):
    """Matriz de un QR (nivel de corrección L, modo byte, versiones 1 a 5).

    Devuelve una lista de filas de booleanos. Sin dependencias.
    """
    datos = texto.encode("utf-8")
    # (versión: bytes de datos, bytes de corrección, centro del patrón de alineación)
    tabla = {1: (19, 7, None), 2: (34, 10, 18), 3: (55, 15, 22),
             4: (80, 20, 26), 5: (108, 26, 30)}
    for ver, (cap, ec, _) in tabla.items():
        if len(datos) + 2 <= cap:
            break
    else:
        raise ValueError("texto demasiado largo para el QR")
    cap, ec, alin = tabla[ver]
    n = 17 + 4 * ver

    bits = "0100" + format(len(datos), "08b") + "".join(format(b, "08b") for b in datos)
    bits += "0" * min(4, cap * 8 - len(bits))
    bits += "0" * (-len(bits) % 8)
    cw = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    for i in range(cap - len(cw)):
        cw.append(0xEC if i % 2 == 0 else 0x11)

    exp, log = [0] * 512, [0] * 256
    x = 1
    for i in range(255):
        exp[i], log[x] = x, i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        exp[i] = exp[i - 255]

    def mul(a, b):
        return 0 if not a or not b else exp[log[a] + log[b]]

    gen = [1]
    for i in range(ec):
        nuevo = [0] * (len(gen) + 1)
        for j, c in enumerate(gen):
            nuevo[j] ^= c
            nuevo[j + 1] ^= mul(c, exp[i])
        gen = nuevo
    resto = list(cw) + [0] * ec
    for i in range(len(cw)):
        f = resto[i]
        if f:
            for j, g in enumerate(gen):
                resto[i + j] ^= mul(g, f)
    palabras = cw + resto[len(cw):]
    flujo = "".join(format(b, "08b") for b in palabras)

    m = [[None] * n for _ in range(n)]

    def poner(r, c, v):
        if 0 <= r < n and 0 <= c < n:
            m[r][c] = v

    def buscador(r0, c0):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                dentro = 0 <= dr <= 6 and 0 <= dc <= 6
                borde = dr in (0, 6) or dc in (0, 6)
                centro = 2 <= dr <= 4 and 2 <= dc <= 4
                poner(r0 + dr, c0 + dc, bool(dentro and (borde or centro)))

    buscador(0, 0)
    buscador(0, n - 7)
    buscador(n - 7, 0)
    for i in range(8, n - 8):
        m[6][i] = m[i][6] = (i % 2 == 0)
    if alin:
        for dr in range(-2, 3):
            for dc in range(-2, 3):
                m[alin + dr][alin + dc] = max(abs(dr), abs(dc)) != 1
    m[n - 8][8] = True
    reservado = [[m[r][c] is not None for c in range(n)] for r in range(n)]
    for i in range(9):
        for r, c in ((8, i), (i, 8)):
            reservado[r][c] = True
    for i in range(8):
        reservado[8][n - 1 - i] = True
        reservado[n - 1 - i][8] = True

    # colocación en zigzag desde la esquina inferior derecha
    k = 0
    c = n - 1
    arriba = True
    while c > 0:
        if c == 6:
            c -= 1
        filas = range(n - 1, -1, -1) if arriba else range(n)
        for r in filas:
            for cc in (c, c - 1):
                if not reservado[r][cc]:
                    v = k < len(flujo) and flujo[k] == "1"
                    k += 1
                    m[r][cc] = v ^ ((r + cc) % 2 == 0)  # máscara 0
        arriba = not arriba
        c -= 2

    # información de formato: nivel L (01), máscara 0
    dato = (0b01 << 3) | 0
    resto_f = dato << 10
    for i in range(14, 9, -1):
        if resto_f >> i & 1:
            resto_f ^= 0x537 << (i - 10)
    fmt = ((dato << 10) | resto_f) ^ 0x5412
    bit = lambda i: bool(fmt >> i & 1)
    for i in range(6):
        m[i][8] = bit(i)
    m[7][8], m[8][8], m[8][7] = bit(6), bit(7), bit(8)
    for i in range(9, 15):
        m[8][14 - i] = bit(i)
    for i in range(8):
        m[8][n - 1 - i] = bit(i)
    for i in range(8, 15):
        m[n - 15 + i][8] = bit(i)
    return [[bool(v) for v in fila] for fila in m]


def qr_svg(texto, modulo=6, margen=4):
    """El QR como SVG en una sola ruta (blanco y negro, listo para incrustar)."""
    m = qr_matriz(texto)
    n = len(m)
    lado = (n + 2 * margen) * modulo
    trazos = []
    for r, fila in enumerate(m):
        c = 0
        while c < n:
            if fila[c]:
                ini = c
                while c < n and fila[c]:
                    c += 1
                trazos.append(f"M{(ini + margen) * modulo} {(r + margen) * modulo}"
                              f"h{(c - ini) * modulo}v{modulo}h-{(c - ini) * modulo}z")
            else:
                c += 1
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {lado} {lado}" '
            f'width="{lado}" height="{lado}" role="img" aria-label="QR">'
            f'<rect width="100%" height="100%" fill="#fff"/>'
            f'<path d="{"".join(trazos)}" fill="#000"/></svg>')


# ---------- inicio de sesión por QR (sin copiar tokens a mano) ----------
# Steam retiró en diciembre de 2026 el endpoint que daba el token web. La
# alternativa es la API de autenticación: se aprueba un QR en la app móvil de
# Steam y Steam entrega un token de acceso de ~24 h. La contraseña nunca pasa
# por este programa. Con un token de refresco web no se puede pedir otro de
# acceso (GenerateAccessTokenForApp responde vacío), así que al caducar hay
# que aprobar otro QR.

def api_post(servicio, campos):
    """POST sin token a la API de autenticación. Devuelve el 'response' o lanza OSError."""
    url = f"{API}/IAuthenticationService/{servicio}/v1/"
    datos = urllib.parse.urlencode(campos).encode()
    req = urllib.request.Request(url, data=datos, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp).get("response", {})
    except urllib.error.HTTPError as e:
        raise OSError(f"{servicio} devolvió HTTP {e.code}") from None
    except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError) as e:
        raise OSError(f"{servicio}: {getattr(e, 'reason', e)}") from None


def qr_iniciar():
    """Pide a Steam un QR. Devuelve (url_del_qr, client_id, request_id)."""
    r = api_post("BeginAuthSessionViaQR", {
        "device_friendly_name": "Steam Families", "platform_type": 2,
        "website_id": "Store"})
    if not r.get("challenge_url") or not r.get("client_id") or not r.get("request_id"):
        raise OSError(tr("Steam no devolvió un QR válido",
                         "Steam did not return a valid QR code"))
    return r["challenge_url"], r["client_id"], r["request_id"]


def qr_esperar(client_id, request_id, espera=180, intervalo=5, en_url=None):
    """Espera a que el QR se apruebe en el móvil. Devuelve el token de acceso.

    Si Steam renueva el QR mientras tanto, se avisa con `en_url(nueva_url)`.
    """
    limite = time.time() + espera
    ultimo = time.time()
    while time.time() < limite:
        time.sleep(intervalo)
        try:
            r = api_post("PollAuthSessionStatus",
                         {"client_id": client_id, "request_id": request_id})
        except OSError:
            # Un corte de red pasajero no debe tumbar la espera del QR.
            continue
        if r.get("new_client_id"):
            client_id = r["new_client_id"]
        # Steam manda un QR nuevo casi en cada consulta; se enseña como mucho cada 30 s.
        if r.get("new_challenge_url") and en_url and time.time() - ultimo > 30:
            ultimo = time.time()
            en_url(r["new_challenge_url"])
        if r.get("access_token"):
            return r["access_token"]
    raise OSError(tr("el QR no se aprobó a tiempo",
                         "the QR code was not approved in time"))


def qr_texto(url):
    """El QR como texto con bloques de medio carácter, para la terminal."""
    m = qr_matriz(url)
    n = len(m)
    borde = [[False] * (n + 4) for _ in range(2)]
    fil = borde + [[False] * 2 + f + [False] * 2 for f in m] + borde
    if len(fil) % 2:
        fil.append([False] * (n + 4))
    out = []
    for r in range(0, len(fil), 2):
        out.append("".join(
            {(False, False): " ", (True, False): "\u2580",
             (False, True): "\u2584", (True, True): "\u2588"}[(fil[r][c], fil[r + 1][c])]
            for c in range(n + 4)))
    return "\n".join(out)


def mostrar_qr(url):
    """Dibuja el QR en la terminal y deja la dirección debajo, por si no se ve bien."""
    try:
        print(qr_texto(url))
    except ValueError:
        pass
    print(url)


_QR = {"estado": "inactivo", "svg": "", "mensaje": ""}
# Token de un QR aprobado sin «recordar»: vive solo aquí, hasta cerrar el programa.
_TOKEN_SESION = {"valor": ""}
_QR_CANDADO = threading.Lock()


def qr_sesion_iniciar(guardar=True):
    """Arranca el inicio de sesión por QR en segundo plano, para la interfaz web.

    Con `guardar=False` el token no toca el disco: se queda en memoria.
    """
    with _QR_CANDADO:
        if _QR["estado"] == "esperando":
            return
        _QR.update(estado="esperando", svg="", mensaje="")

    def dibuja(url):
        if not url.startswith("https://s.team/"):
            raise OSError(tr("Steam devolvió una dirección inesperada",
                         "Steam returned an unexpected address"))
        _QR["svg"] = qr_svg(url)

    def trabajo():
        try:
            url, cid, rid = qr_iniciar()
            dibuja(url)
            token = qr_esperar(cid, rid, espera=300, en_url=dibuja)
            if not guardar:
                _TOKEN_SESION["valor"] = token
            elif guardar_token(token):
                _TOKEN_SESION["valor"] = ""
            else:
                raise OSError(tr("no pude guardar el token en este equipo",
                         "could not store the token on this computer"))
            _QR.update(estado="ok", svg="", mensaje="")
        except (OSError, ValueError) as e:
            _QR.update(estado="error", svg="", mensaje=str(e))

    threading.Thread(target=trabajo, daemon=True).start()


def iniciar_sesion_qr():
    """Flujo de línea de comandos: muestra el QR, espera y guarda el token."""
    try:
        url, cid, rid = qr_iniciar()
        print(tr("Escanea el QR con la app móvil de Steam (Steam Guard > Iniciar sesión con QR).",
                 "Scan the QR code with the Steam mobile app (Steam Guard). Approve only this code."))
        mostrar_qr(url)
        token = qr_esperar(cid, rid, en_url=mostrar_qr)
    except OSError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if not guardar_token(token):
        print(tr("error: no pude guardar el token en este equipo",
                 "error: could not store the token on this computer"), file=sys.stderr)
        return 1
    print(tr("Token guardado (dura unas 24 h).",
                 "Token stored (it lasts about 24 h)."))
    # Comprobación honesta con las mismas llamadas que usa la exportación.
    try:
        fam = api_get_simple("IFamilyGroupsService/GetFamilyGroupForUser/v1", {
            "access_token": token, "steamid": steamid_del_token_sin_validar(token),
            "include_family_group_response": "true"})
        grupo = fam.get("family_groupid")
        if not grupo:
            print(tr("Steam acepta el token, pero esta cuenta no tiene grupo familiar.",
                 "Steam accepts the token, but this account has no family group."))
            return 0
        lib = api_get_simple("IFamilyGroupsService/GetSharedLibraryApps/v1", {
            "access_token": token, "family_groupid": grupo, "include_own": "true"})
        n = len(lib.get("apps", []))
        print(tr(f"Steam acepta el token: {n} apps en la biblioteca familiar.",
                 f"Steam accepts the token: {n} apps in the family library."))
    except urllib.error.HTTPError as e:
        print(tr(f"Steam rechaza este token para el grupo familiar (HTTP {e.code}).",
                 f"Steam rejects this token for the family group (HTTP {e.code})."))
    except Exception as e:
        print(tr(f"No se pudo comprobar el grupo familiar: {e}",
                 f"Could not check the family group: {e}"))
    return 0


def api_get_simple(metodo, params):
    url = f"{API}/{metodo}/?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=30) as r:
        return json.load(r).get("response", {})


def steamid_del_token_sin_validar(jwt):
    parte = jwt.split(".")[1]
    parte += "=" * (-len(parte) % 4)
    return str(json.loads(base64.urlsafe_b64decode(parte))["sub"])


def olvidar_clave():
    _olvidar_secreto(ruta_clave())


def carpeta_de_datos(texto):
    """Comprueba la ruta antes de tocar nada y explica el problema."""
    texto = (texto or "").strip()
    if not texto:
        raise SystemExit(tr("la carpeta de datos está vacía. Pasa --datos <ruta>.",
                            "the data folder is empty. Pass --datos <path>."))
    raros = sorted({c for c in texto if c in PROHIBIDOS}) if os.name == "nt" else []
    if raros:
        raise SystemExit(tr(
            f"la ruta de datos lleva caracteres no válidos: {texto}\n"
            f"sobran {', '.join(raros)}. Suele pasar cuando el .cmd pasa \"%~dp0\" "
            "y la barra final se come la comilla: usa \"%~dp0.\".",
            f"the data path has invalid characters: {texto}\n"
            f"remove {', '.join(raros)}. This usually happens when the .cmd passes "
            "\"%~dp0\" and the trailing slash eats the quote: use \"%~dp0.\"."))
    ruta = Path(texto).expanduser()
    try:
        ruta = ruta.resolve()
    except OSError as e:
        raise SystemExit(tr(f"no puedo resolver la ruta {texto}: {e}",
                            f"cannot resolve the path {texto}: {e}"))
    if ruta.exists() and not ruta.is_dir():
        raise SystemExit(tr(f"{ruta} existe y no es una carpeta.",
                            f"{ruta} exists and it is not a folder."))
    try:
        ruta.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise SystemExit(tr(f"no puedo crear o abrir la carpeta {ruta}: {e}",
                            f"cannot create or open the folder {ruta}: {e}"))
    if not ruta.is_dir():
        raise SystemExit(tr(f"{ruta} no es una carpeta.",
                            f"{ruta} is not a folder."))
    try:
        prueba = ruta / ".escritura.tmp"
        prueba.write_text("ok", encoding="utf-8")
        prueba.unlink()
    except OSError as e:
        raise SystemExit(tr(f"la carpeta {ruta} no admite escritura: {e}",
                            f"the folder {ruta} is not writable: {e}"))
    return ruta


_CANDADOS_DATOS = []


def bloquear_datos(datos):
    """Un solo proceso por carpeta de datos. El sistema suelta el cerrojo al cerrar."""
    ruta = Path(datos) / ".lock"
    try:
        fichero = open(ruta, "a+b")
    except OSError as e:
        die(tr(f"no puedo abrir el cerrojo de {datos}: {e}",
               f"cannot open the lock in {datos}: {e}"))
    try:
        fichero.write(b"l")
        fichero.flush()
        fichero.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fichero.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fichero.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fichero.close()
        die(tr(f"ya hay otra ventana de Steam Families usando {datos}",
               f"another Steam Families window is already using {datos}"))
    _CANDADOS_DATOS.append(fichero)
    return fichero


def liberar_datos(fichero):
    if fichero is None:
        return
    try:
        if os.name == "nt":
            import msvcrt
            fichero.seek(0)
            msvcrt.locking(fichero.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fichero.fileno(), fcntl.LOCK_UN)
    except (OSError, ValueError):
        pass
    try:
        fichero.close()
    except OSError:
        pass
    if fichero in _CANDADOS_DATOS:
        _CANDADOS_DATOS.remove(fichero)


def estado(datos: Path):
    snap = leer_json(datos / "snapshot.json")
    nov = leer_json(datos / "novedades.json")
    juegos = snap.get("juegos") or {}
    yo = snap.get("yo", "")
    prestados = sum(1 for j in juegos.values() if yo not in j.get("o", []))
    jugables = sum(1 for j in juegos.values() if yo not in j.get("o", []) and j.get("p"))
    horas = 0
    csv_path = datos / "library.csv"
    if csv_path.exists():
        import csv as _csv
        try:
            with csv_path.open(encoding="utf-8-sig", newline="") as f:
                for r in _csv.DictReader(f):
                    if (r.get("source") or "") != "family":
                        continue
                    try:
                        horas += int(float(r.get("playtime_minutes") or 0))
                    except (TypeError, ValueError):
                        pass
        except Exception:
            pass
    nombres = snap.get("nombres", {}) or {}
    return {
        "ok": True,
        "primera": not bool(juegos),
        "grupo": snap.get("grupo", ""),
        "juegos": len(juegos),
        "prestados": prestados,
        "jugables": jugables,
        "horas": round(horas / 60, 1),
        "nombres": nombres,
        "sin_nombre": sum(1 for v in nombres.values() if str(v).startswith("Miembro ")),
        "actualizado": snap.get("fecha", ""),
        "yo": yo,
        "novedades": nov.get("eventos", []),
        "fecha_novedades": nov.get("fecha", ""),
        "token": estado_token(),
        "ficheros": {k: (datos / v[0]).exists() for k, v in FICHEROS.items()},
    }


class Servidor(ThreadingHTTPServer):
    # En Windows, SO_REUSEADDR deja que dos procesos escuchen el mismo puerto:
    # mejor que falle y que la app busque el siguiente libre.
    allow_reuse_address = False
    daemon_threads = True


class Handler(BaseHTTPRequestHandler):
    datos = Path(".")
    servidor = None
    cada = 6.0


    def log_message(self, *args):
        pass

    def _enviar(self, codigo, cuerpo, tipo="application/json; charset=utf-8", extra=None):
        if isinstance(cuerpo, (dict, list)):
            cuerpo = json.dumps(cuerpo, ensure_ascii=False)
        datos = cuerpo.encode("utf-8") if isinstance(cuerpo, str) else cuerpo
        self.send_response(codigo)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(datos)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                         "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                         "connect-src 'self'; object-src 'none'; base-uri 'none'; "
                         "form-action 'self'")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(datos)

    def do_GET(self):
        try:
            self._get()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self._fallo(e)

    def do_POST(self):
        try:
            self._post()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self._fallo(e)

    def _fallo(self, e):
        try:
            self._enviar(500, {"ok": False,
                               "error": tr(f"Fallo interno: {type(e).__name__}: {e}",
                                          f"Internal error: {type(e).__name__}: {e}")})
        except Exception:
            pass

    def _origen_ok(self):
        """Solo acepta POST de la propia página: evita que otra web toque los datos."""
        origen = self.headers.get("Origin")
        if not origen:
            return True
        puerto = self.servidor.server_address[1]
        return origen in (f"http://127.0.0.1:{puerto}", f"http://localhost:{puerto}")

    def _host_ok(self):
        """Rechaza peticiones con otro Host: corta el DNS rebinding hacia 127.0.0.1."""
        host = (self.headers.get("Host") or "").lower()
        puerto = self.servidor.server_address[1]
        return host in (f"127.0.0.1:{puerto}", f"localhost:{puerto}")

    def _get(self):
        if not self._host_ok():
            self._enviar(403, {"ok": False, "error": tr("host no permitido", "host not allowed")})
            return
        consulta = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        idioma((consulta.get("lang") or [""])[0])
        pedida = urllib.parse.urlparse(self.path).path
        if pedida in ("/", "/index.html"):
            self._enviar(200, PAGINA.replace("__VERSION__", VERSION).replace("__LANG__", idioma()), "text/html; charset=utf-8")
            return
        if pedida == "/api/estado":
            self._enviar(200, estado(self.datos))
            return
        if pedida == "/api/token":
            self._enviar(200, dict(estado_token(), ok=True))
            return
        if pedida == "/api/qr":
            self._enviar(200, dict(_QR, ok=True))
            return
        if pedida == "/api/clave":
            self._enviar(200, {"ok": True, "guardada": bool(leer_clave())})
            return
        if pedida == "/api/progreso":
            self._enviar(200, leer_progreso())
            return
        if pedida == "/api/ajustes":
            self._enviar(200, {"ok": True, "cada": self.cada})
            return
        if pedida == "/datos.zip":
            self._enviar(200, self._zip_datos(), "application/zip",
                         {"Content-Disposition": 'attachment; filename="steam-families-datos.zip"'})
            return
        if pedida in FICHEROS:
            nombre, tipo = FICHEROS[pedida]
            ruta = self.datos / nombre
            if not ruta.exists():
                self._enviar(404, {"ok": False, "error": tr(f"todavía no existe {nombre}",
                                                            f"{nombre} does not exist yet")})
                return
            try:
                contenido = ruta.read_bytes()
            except OSError as e:
                self._enviar(500, {"ok": False, "error": tr(f"no puedo leer {nombre}: {e}",
                                                            f"cannot read {nombre}: {e}")})
                return
            self._enviar(200, contenido, tipo,
                         {"Content-Disposition": f'inline; filename="{nombre}"'})
            return
        self._enviar(404, {"ok": False, "error": tr("no existe", "not found")})

    def _leer_cliente(self):  # pragma: no cover
        """Cierra Steam, espera a que suelte el fichero y guarda su token."""
        if os.name != "nt":
            self._enviar(400, {"ok": False, "error": tr(
                "esto solo funciona en Windows", "this only works on Windows")})
            return
        juego = _juego_abierto()
        if juego:
            self._enviar(409, {"ok": False, "codigo": "juego_abierto", "error": tr(
                f"hay un juego abierto en Steam (appid {juego}). Ciérralo y vuelve a intentarlo",
                f"a game is running on Steam (appid {juego}). Close it and try again")})
            return
        if not CANDADO.acquire(blocking=False):
            self._enviar(409, {"ok": False, "codigo": "ocupado", "error": tr(
                "ya hay una actualización en curso. Espera a que termine.",
                "an update is already running. Wait until it finishes.")})
            return
        try:
            if not _steam_uri("steam://exit"):
                self._enviar(500, {"ok": False, "codigo": "sin_steam", "error": tr(
                    "no he podido cerrar Steam. Ciérralo tú y vuelve a pulsar Actualizar.",
                    "I could not close Steam. Close it yourself and press Update again.")})
                return
            limite = time.time() + ESPERA_CIERRE
            while time.time() < limite and _cookies_bloqueadas():
                time.sleep(0.35)
            if _cookies_bloqueadas():
                self._enviar(504, {"ok": False, "codigo": "steam_abierto", "error": tr(
                    "Steam sigue abierto. Ciérralo tú y vuelve a pulsar Actualizar.",
                    "Steam is still open. Close it yourself and press Update again.")})
                return
            token = token_del_cliente()
            if not token:
                self._enviar(500, {"ok": False, "codigo": "sin_token", "error": tr(
                    "Steam se ha cerrado pero no he encontrado el token. Ábrelo, entra en tu cuenta y vuelve a intentarlo.",
                    "Steam closed but no token was found. Open it, sign in and try again.")})
                return
            guardar_token(token)
        finally:
            CANDADO.release()
            time.sleep(ESPERA_REAPERTURA)
            _abrir_steam()
        self._enviar(200, {"ok": True, "caduca": caduca_token(token),
                           "token": estado_token()})

    def _zip_datos(self):
        """Los ficheros generados, en un ZIP para llevárselos o hacer copia."""
        memoria = io.BytesIO()
        with zipfile.ZipFile(memoria, "w", zipfile.ZIP_DEFLATED) as z:
            for nombre in ("library.csv", "snapshot.json", "prestados.csv",
                           "prestados.txt", "novedades.txt", "novedades.json",
                           "historial.csv", "panel.html"):
                ruta = self.datos / nombre
                try:
                    if ruta.is_file():
                        z.write(ruta, arcname=nombre)
                except OSError:
                    continue
        return memoria.getvalue()

    def _post(self):
        if not self._host_ok():
            self._enviar(403, {"ok": False, "error": tr("host no permitido", "host not allowed")})
            return
        if not self._origen_ok():
            self._enviar(403, {"ok": False, "error": tr("petición de otro sitio: solo vale desde esta página",
                                                        "request from another site: only this page is allowed")})
            return
        try:
            largo = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            largo = 0
        if largo > 100_000:
            # Se lee y se tira el cuerpo antes de contestar: si no, Windows cierra
            # la conexión con datos pendientes y el cliente ve un reset.
            restante = min(largo, 1_000_000)
            while restante > 0:
                trozo = self.rfile.read(min(65536, restante))
                if not trozo:
                    break
                restante -= len(trozo)
            self._enviar(413, {"ok": False, "error": tr("cuerpo demasiado grande", "body too large")})
            return
        try:
            cuerpo = json.loads(self.rfile.read(largo) or b"{}")
        except Exception:
            self._enviar(400, {"ok": False, "error": tr("JSON inválido", "invalid JSON")})
            return
        if not isinstance(cuerpo, dict):
            self._enviar(400, {"ok": False, "error": tr("esperaba un objeto JSON", "expected a JSON object")})
            return
        idioma(cuerpo.get("idioma"))

        if self.path == "/api/qr/iniciar":
            qr_sesion_iniciar(bool(cuerpo.get("guardar", True)))
            self._enviar(200, {"ok": True})
            return

        if self.path == "/api/leer-cliente":
            self._leer_cliente()
            return

        if self.path == "/api/actualizar":
            guardado = _leer_secreto(ruta_token())
            token = normaliza_token(str(cuerpo.get("token") or ""))
            if not token:
                # La página ya no recibe el token: si está guardado, se usa aquí.
                token = _TOKEN_SESION["valor"] or leer_token() or ""
            if not token:
                caducado = bool(guardado) and token_caducado(guardado)
                if _cookies_bloqueadas():
                    codigo = "token_bloqueado"
                    error = tr(
                        "Steam tiene bloqueado su fichero de cookies mientras está abierto. Inicia sesión con el QR, o ciérralo un momento y vuelve a pulsar Actualizar",
                        "Steam keeps its cookie file locked while it is open. Sign in with the QR code, or close it for a moment and press Update again",
                    )
                else:
                    codigo = "token_caducado" if caducado else "token_ausente"
                    if os.name != "nt":
                        error = tr(
                            "no hay token: inicia sesión con el QR o pega uno a mano",
                            "there is no token: sign in with the QR code or paste one by hand",
                        )
                    elif caducado:
                        error = tr(
                            "la sesión guardada ha caducado y el cliente de Steam no tiene otra. Inicia sesión con el QR o pega un token a mano",
                            "the stored session has expired and the Steam client has no fresh one. Sign in with the QR code or paste a token by hand",
                        )
                    else:
                        error = tr(
                            "no hay token: inicia sesión con el QR o pega uno a mano",
                            "there is no token: sign in with the QR code or paste one by hand",
                        )
                self._enviar(400, {"ok": False, "codigo": codigo, "error": error})
                return
            if len(token) > 4000:
                self._enviar(400, {"ok": False, "codigo": "token_invalido",
                                   "error": tr("eso no es un token", "that is not a token")})
                return
            if caducidad_token(token) is None:
                self._enviar(400, {"ok": False, "codigo": "token_invalido", "error": tr(
                    "el token no parece un JWT de Steam o está cortado. Copia el valor entero de la cookie steamLoginSecure",
                    "the token does not look like a Steam JWT or it is truncated. Copy the whole steamLoginSecure cookie value",
                )})
                return
            if token_caducado(token):
                _TOKEN_SESION["valor"] = ""
                self._enviar(400, {"ok": False, "codigo": "token_caducado", "error": tr(
                    "ese token ya ha caducado. Inicia sesión con el QR para tener uno nuevo",
                    "that token has already expired. Sign in with the QR code to get a new one",
                )})
                return
            api_key = str(cuerpo.get("api_key") or "").strip()
            if api_key and not (len(api_key) == 32
                                and all(c in "0123456789abcdefABCDEF" for c in api_key)):
                self._enviar(400, {"ok": False, "error": tr(
                    "la API key debe tener 32 caracteres hexadecimales (0-9, a-f)",
                    "the API key must be 32 hexadecimal characters (0-9, a-f)")})
                return
            if not api_key:
                api_key = leer_clave() or ""
            if not CANDADO.acquire(blocking=False):
                self._enviar(409, {"ok": False, "error": tr(
                    "Ya hay una actualización en curso. Espera a que termine.",
                    "An update is already running. Wait until it finishes.")})
                return
            try:
                ok, mensaje = ejecutar(self.datos, token, api_key, aviso=progreso)
            finally:
                parar_progreso()
                CANDADO.release()
            if not ok:
                self._enviar(500, {"ok": False, "error": mensaje})
                return
            if cuerpo.get("guardar", True):
                guardar_token(token)
                if api_key:
                    guardar_clave(api_key)
            else:
                olvidar_token()
                olvidar_clave()
            datos = estado(self.datos)
            datos["log"] = mensaje
            datos["caduca"] = caduca_token(token)
            datos["token"] = estado_token()
            self._enviar(200, datos)
            return

        if self.path == "/api/ajustes":
            try:
                cada = float(cuerpo.get("cada"))
            except (TypeError, ValueError):
                self._enviar(400, {"ok": False, "error": tr(
                    "cada debe ser un número de horas",
                    "cada must be a number of hours")})
                return
            if cada < 0 or cada > 168:
                self._enviar(400, {"ok": False, "error": tr(
                    "como mucho 168 horas", "at most 168 hours")})
                return
            type(self).cada = cada
            guardar_ajustes(self.datos, cada)
            self._enviar(200, {"ok": True, "cada": cada})
            return

        if self.path == "/api/detener":
            self._enviar(200, {"ok": True})
            threading.Thread(target=self.servidor.shutdown, daemon=True).start()
            return

        if self.path == "/api/olvidar":
            olvidar_token()
            _TOKEN_SESION["valor"] = ""
            olvidar_clave()
            self._enviar(200, {"ok": True})
            return

        self._enviar(404, {"ok": False, "error": tr("no existe", "not found")})


PAGINA = r"""<!doctype html>
<html lang="__LANG__">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'><rect width='16' height='16' rx='3' fill='%2366c0f4'/><text x='8' y='12' font-size='10' font-family='sans-serif' text-anchor='middle' fill='%2312151a'>S</text></svg>">
<title>Steam Families</title>
<script>try{const t=localStorage.getItem("sf-tema");document.documentElement.dataset.tema=(t==="claro"||t==="oscuro")?t:(matchMedia("(prefers-color-scheme: light)").matches?"claro":"oscuro");}catch(e){}</script>
<style>
:root { --fondo:#12151a; --panel:#1a1f26; --borde:#2a313b; --texto:#dfe6ee; --suave:#8b98a8; --acento:#66c0f4; --verde:#7bd88f; --rojo:#e06c6c; }
* { box-sizing:border-box; }
body { margin:0; background:var(--fondo); color:var(--texto); font-family:"Segoe UI",system-ui,-apple-system,sans-serif; font-size:14px; line-height:1.5; }
main { max-width:880px; margin:0 auto; padding:32px 22px 60px; }
.cabecera { display:flex; align-items:flex-start; gap:12px; }
.cabecera .texto { flex:1 1 auto; min-width:0; }
h1 { font-size:24px; margin:0 0 4px; }
.sub { color:var(--suave); margin:0 0 26px; }
.idiomas { display:flex; border:1px solid var(--borde); border-radius:6px; overflow:hidden; margin-top:4px; flex:0 0 auto; }
.idiomas button { background:#232a33; color:var(--suave); border:0; border-radius:0; padding:5px 9px; font-size:12px; line-height:1; font-family:inherit; cursor:pointer; }
.idiomas button:hover { background:#2b333d; color:var(--texto); }
.idiomas button[aria-pressed="true"] { background:#22303c; color:var(--acento); }
.paso { background:var(--panel); border:1px solid var(--borde); border-radius:10px; padding:18px 20px; margin-bottom:14px; }
.paso h2 { font-size:14px; margin:0 0 10px; text-transform:uppercase; letter-spacing:.05em; color:var(--suave); }
a { color:var(--acento); }
code { background:#0e1116; border:1px solid var(--borde); border-radius:4px; padding:1px 5px; font-size:12px; }
.fila { display:flex; gap:8px; flex-wrap:wrap; }
input[type=password], input[type=text] { flex:1 1 320px; min-width:220px; background:#0e1116; color:var(--texto); border:1px solid var(--borde); border-radius:6px; padding:9px 11px; font:inherit; }
input:focus { outline:none; border-color:var(--acento); }
button { background:#2a6f97; color:#fff; border:none; border-radius:6px; padding:9px 16px; font:inherit; cursor:pointer; }
button:hover { background:#3583b0; }
button:disabled { opacity:.55; cursor:default; }
button.sec { background:#232a33; color:var(--texto); border:1px solid var(--borde); }
button.sec:hover { background:#2b333d; }
#estado { margin-top:10px; min-height:22px; font-size:13px; color:var(--suave); }
#avisoToken { margin:0 0 12px; padding:10px 12px; border:1px solid #5a4a22; border-radius:8px; background:#241f11; color:var(--ambar); font-size:13px; }
#avisoToken a { color:var(--ambar); margin-left:8px; font-weight:600; white-space:nowrap; }
html[data-tema="claro"] #avisoToken { background:#fdf6e3; border-color:#e2c98a; color:#8a5a00; }
html[data-tema="claro"] #avisoToken a { color:#8a5a00; }
.error { color:var(--rojo); white-space:pre-wrap; }
.tarjetas { display:flex; gap:10px; flex-wrap:wrap; margin:6px 0 4px; }
.tarjeta { flex:1 1 130px; background:#0e1116; border:1px solid var(--borde); border-radius:8px; padding:12px 14px; }
.tarjeta b { display:block; font-size:22px; font-weight:600; }
.tarjeta span { color:var(--suave); font-size:12px; }
.nota { margin:10px 0 0; padding:9px 12px; border-radius:8px; background:#241f11; border:1px solid #5a4a22; color:#e0b341; font-size:13px; }
.nota a { color:#e0b341; }
#actualizado { margin:8px 0 0; color:var(--suave); font-size:12px; }
#actualizado.viejo { color:#e0b341; }
table { width:100%; border-collapse:collapse; margin-top:8px; }
th, td { text-align:left; padding:7px 8px; border-bottom:1px solid #1e242c; font-size:13px; }
th { color:var(--suave); font-size:11px; text-transform:uppercase; letter-spacing:.04em; }
td.quien { color:var(--suave); }
.si { color:var(--verde); }
.no { color:var(--rojo); }
details summary { cursor:pointer; color:var(--suave); font-size:13px; }
details ol { margin:8px 0 0 18px; padding:0; color:var(--suave); font-size:13px; }
.pie { margin-top:26px; color:var(--suave); font-size:12px; }
.pie .version { color:#5d6773; }
label.check { display:flex; align-items:center; gap:8px; color:var(--suave); font-size:13px; }
label.check input { accent-color:var(--acento); }
.seguridad { margin:8px 0 0 18px; padding:0; color:var(--suave); font-size:13px; }
.seguridad li { margin-bottom:6px; }
.acciones { display:flex; gap:8px; align-items:center; margin-top:4px; }
html[data-tema="claro"] { --fondo:#f6f7f9; --panel:#ffffff; --borde:#d5dbe3; --texto:#1b2430; --suave:#5c6878; --acento:#1a6fa8; --verde:#1d7a3e; --rojo:#b03030; }
html[data-tema="claro"] code { background:#eef2f7; }
html[data-tema="claro"] input[type=password], html[data-tema="claro"] input[type=text] { background:#fff; }
html[data-tema="claro"] button.sec { background:#f1f3f6; color:#374151; }
html[data-tema="claro"] button.sec:hover { background:#e6ebf1; }
html[data-tema="claro"] .idiomas button { background:#f1f3f6; }
html[data-tema="claro"] .idiomas button[aria-pressed="true"] { background:#e3eef7; }
html[data-tema="claro"] .tarjeta { background:#fff; }
html[data-tema="claro"] .nota { background:#fdf6e3; border-color:#e5c98a; color:#8a5a00; }
</style>
</head>
<body>
<main>
  <div class="cabecera">
    <div class="texto">
      <h1>Steam Families</h1>
      <p class="sub" data-t="sub">Exporta tu biblioteca familiar, separa lo que te prestan y detecta qué ha entrado nuevo.</p>
    </div>
    <div class="acciones">
      <button type="button" id="tema" class="sec" aria-label="Tema">Oscuro</button>
      <div class="idiomas" role="group" aria-label="Idioma" data-ta="idioma">
        <button type="button" data-idioma="es" aria-pressed="true" title="Español">ES</button>
        <button type="button" data-idioma="en" aria-pressed="false" title="English">EN</button>
      </div>
    </div>
  </div>

  <section class="paso">
    <h2 data-t="paso1">Paso 1 · Steam</h2>
    <p style="margin:0 0 10px" data-th="paso1Texto">
      Pulsa el botón y escanea el QR con la app móvil de Steam. La contraseña no pasa por este programa.
    </p>
    <div class="fila">
      <button id="qrIniciar" type="button" data-t="qrBoton">Iniciar sesión con QR</button>
    </div>
    <div id="qrCaja" hidden style="margin-top:12px">
      <div id="qrImagen" style="max-width:240px;border-radius:6px;overflow:hidden"></div>
      <p id="qrTexto" style="color:var(--suave);font-size:13px;margin:8px 0" role="status"></p>
    </div>
    <details style="margin-top:12px">
      <summary data-t="porQue">¿De dónde sale el token?</summary>
      <ol>
        <li data-t="porQue1">Steam guarda la sesión de su navegador interno en una cookie llamada <code>steamLoginSecure</code>.</li>
        <li data-t="porQue2">El programa descifra esa cookie en tu equipo con la clave de Windows y usa el JWT que lleva dentro.</li>
        <li data-t="porQue3">El JWT caduca en unas 24 horas. Mientras el cliente siga abierto, se renueva solo.</li>
      </ol>
    </details>
  </section>

  <section class="paso">
    <h2 data-t="paso2">Paso 2 · Actualiza</h2>
    <div id="avisoToken" role="alert" hidden>
      <span id="avisoTokenTexto"></span>
      <a id="renovarToken" href="#" data-t="renovarToken">Iniciar sesión con QR</a>
      <button id="leerCliente" type="button" data-t="leerCliente" hidden>Cerrar Steam y leer el token</button>
    </div>
    <div class="fila">
      <button id="lanzar" type="button" data-t="lanzar">Actualizar</button>
    </div>
    <details style="margin-top:12px" id="manual">
      <summary data-t="manualTitulo">Pegar el token a mano</summary>
      <p style="color:var(--suave);font-size:13px;margin:8px 0" data-th="manualTexto">
        Solo hace falta si el programa no encuentra el cliente de Steam. Abre la tienda en el
        navegador, entra en tu cuenta, pulsa F12 y ve a <b>Application → Cookies →
        store.steampowered.com</b>. Copia el valor de <code>steamLoginSecure</code> entero:
        vale tal cual, con el SteamID y el <code>||</code> delante.
      </p>
      <div class="fila">
        <input id="token" type="password" data-tp="tokenPlaceholder" data-ta="tokenEtiqueta" placeholder="steamLoginSecure, o solo la parte de después de ||" autocomplete="off" spellcheck="false">
        <button id="pegar" type="button" class="sec" data-t="pegar">Pegar</button>
        <button id="ver" type="button" class="sec" data-t="mostrar">Mostrar</button>
      </div>
    </details>
    <details style="margin-top:8px">
      <summary data-t="guardaTitulo">Qué guarda y qué no</summary>
      <ul class="seguridad">
        <li data-th="guarda1"><b>La cookie no sale de tu equipo.</b> Se descifra en memoria para sacar el token y no se envía a ningún sitio.</li>
        <li data-th="guarda2">El JWT caduca en 24 h. Si marcas «recordar», queda cifrado con DPAPI en <code>%LOCALAPPDATA%\SteamFamilies\token.bin</code>; en Linux y macOS, con permisos 600 en <code>~/.local/share/steam-families/</code>.</li>
        <li data-t="guarda3">No se envía nada a ningún servidor propio: las únicas conexiones son a la API de Steam.</li>
        <li data-th="guarda4">Puedes borrarlo cuando quieras con <b>olvidar</b>.</li>
      </ul>
    </details>
    <details style="margin-top:8px">
      <summary data-t="duenosTitulo">¿Los dueños salen como «Miembro 1»?</summary>
      <p style="color:var(--suave);font-size:13px;margin:8px 0" data-th="duenosTexto">
        Steam limita las consultas de nombres cuando se piden muchas seguidas. Con una
        <a href="https://steamcommunity.com/dev/apikey" target="_blank" rel="noopener">API key gratuita</a>
        salen siempre. Solo se usa durante esta consulta y no se guarda.
      </p>
      <input id="apikey" type="text" data-tp="apiKeyPlaceholder" data-ta="apiKeyEtiqueta" placeholder="API key de Steam (opcional)" autocomplete="off" spellcheck="false" style="width:100%">
    </details>
    <div id="estado" role="status" aria-live="polite"></div>
    <label class="check" style="margin-top:10px">
      <input type="checkbox" id="recordar" checked>
      <span data-t="recordar">Recordar el token y la API key en este equipo, cifrados</span>
      <a href="#" id="olvidar" style="margin-left:10px" data-t="olvidar">olvidar</a>
    </label>
  </section>

  <section class="paso" id="resultado" hidden>
    <h2 data-t="resultado">Resultado</h2>
    <div class="tarjetas" id="tarjetas"></div>
    <div id="avisoNombres"></div>
    <p id="actualizado"></p>
    <div id="novedades"></div>
    <div class="fila" style="margin-top:14px">
      <button class="sec" onclick="window.open('/panel.html','_blank')" data-t="abrirPanel">Abrir panel</button>
      <button class="sec" onclick="window.open('/prestados.csv','_blank')" data-t="abrirCsv">Abrir CSV de prestados</button>
      <button class="sec" onclick="window.open('/novedades.txt','_blank')" data-t="abrirNovedades">Abrir novedades</button>
      <button class="sec" onclick="window.open('/historial.csv','_blank')" data-t="historial">Historial</button>
      <button class="sec" onclick="window.open('/datos.zip','_blank')" data-t="descargarZip">Descargar todo (ZIP)</button>
    </div>
  </section>

  <p class="pie">
    <span data-th="pie">Todo se ejecuta en tu ordenador y la cookie de Steam no se envía a ningún sitio. Si marcas «recordar», el token queda guardado solo para tu usuario: cifrado con DPAPI en Windows, permisos 600 en Linux y macOS.</span>
    <a href="#" id="detener" data-t="detener">Detener la interfaz</a>
    · <span class="version">v__VERSION__</span>
  </p>
</main>

<script>
const TEXTOS = {
  es: {
    sub: "Exporta tu biblioteca familiar, separa lo que te prestan y detecta qué ha entrado nuevo.",
    qrBoton: 'Iniciar sesión con QR',
    renovarToken: 'Iniciar sesión con QR',
    qrPreparando: 'Pidiendo el QR a Steam…',
    qrEscanea: 'Escanéalo con la app móvil de Steam. Aprueba solo el código que ves aquí.',
    qrFallo: 'No se pudo iniciar sesión.',
    paso1: 'Paso 1 · Inicia sesión con Steam',
    paso1Texto: 'Pulsa el botón y escanea el QR con la app móvil de Steam (<b>Steam Guard</b>). La contraseña no pasa por este programa. En Windows, si Steam está cerrado, la app usa la sesión del cliente y no hace falta el QR.',
    porQue: "¿De dónde sale el token?",
    porQue1: 'Con el QR, Steam entrega el token al aprobarlo en el móvil. Funciona en Windows, Linux y macOS, con Steam abierto o cerrado.',
    porQue2: 'En Windows, la app también puede leerlo de la cookie <code>steamLoginSecure</code> del cliente: la descifra en tu equipo con la clave de Windows. Solo con Steam cerrado.',
    porQue3: 'El token caduca en unas 24 horas. Steam no deja renovarlo solo por QR: al caducar se escanea otro.',
    paso2: "Paso 2 · Actualiza",
    tokenPlaceholder: "steamLoginSecure, o solo la parte de después de ||",
    tokenEtiqueta: "Token de Steam",
    pegar: "Pegar",
    mostrar: "Mostrar",
    ocultar: "Ocultar",
    lanzar: "Actualizar",
    leerCliente: "Cerrar Steam y leer el token",
    leerClienteConfirm: "Se cierra Steam unos segundos y se vuelve a abrir. Si tienes un juego abierto, ciérralo antes. ¿Continuar?",
    leerClienteEspera: "Cerrando Steam y leyendo el token…",
    manualTitulo: "Pegar el token a mano",
    manualTexto: 'Hace falta si el programa no encuentra el cliente o si Steam está abierto, porque entonces no deja leer su fichero. Abre la tienda en el navegador, entra en tu cuenta, pulsa F12 y ve a <b>Application → Cookies → store.steampowered.com</b>. Copia el valor de <code>steamLoginSecure</code> entero: vale tal cual, con el SteamID y el <code>||</code> delante.',
    guardaTitulo: "Qué guarda y qué no",
    guarda1: "<b>La cookie no sale de tu equipo.</b> Se descifra en memoria para sacar el token y no se envía a ningún sitio.",
    guarda2: 'El JWT caduca en 24 h. Si marcas «recordar», queda cifrado con DPAPI en <code>%LOCALAPPDATA%\\SteamFamilies\\token.bin</code>; en Linux y macOS, con permisos 600 en <code>~/.local/share/steam-families/</code>.',
    guarda3: "No se envía nada a ningún servidor propio: las únicas conexiones son a la API de Steam.",
    guarda4: "Puedes borrarlo cuando quieras con <b>olvidar</b>.",
    duenosTitulo: "¿Los dueños salen como «Miembro 1»?",
    duenosTexto: 'Steam limita las consultas de nombres cuando se piden muchas seguidas. Con una <a href="https://steamcommunity.com/dev/apikey" target="_blank" rel="noopener">API key gratuita</a> salen siempre. Solo se usa durante esta consulta y no se guarda.',
    apiKeyPlaceholder: "API key de Steam (opcional)",
    apiKeyEtiqueta: "API key de Steam",
    claveGuardada: "API key guardada (escribe otra para cambiarla)",
    recordar: "Recordar el token y la API key en este equipo, cifrados",
    olvidar: "olvidar",
    sinNombreAviso: "Hay %n% miembros sin nombre. Pega una API key gratuita y vuelve a actualizar:",
    sinNombreUno: "Hay 1 miembro sin nombre. Pega una API key gratuita y vuelve a actualizar:",
    pedirClave: "consíguela aquí",
    actualizado: "Actualizado el",
    viejo: "datos de hace más de un día: vuelve a actualizar con un token nuevo",
    resultado: "Resultado",
    abrirPanel: "Abrir panel",
    abrirCsv: "Abrir CSV de prestados",
    abrirNovedades: "Abrir novedades",
    descargarZip: "Descargar todo (ZIP)",
    historial: "Historial",
    pie: 'Todo se ejecuta en tu ordenador y la cookie de Steam no se envía a ningún sitio. Si marcas «recordar», el token queda guardado solo para tu usuario: cifrado con DPAPI en Windows, permisos 600 en Linux y macOS.',
    detener: "Detener la interfaz",
    juegos: "juegos",
    prestados: "prestados",
    jugablesAhora: "jugables ahora",
    horasPrestados: "horas en prestados",
    nuevo: "nuevo",
    fuera: "fuera",
    otroDueno: "otro dueño",
    otroMiembro: "otro miembro",
    tu: "tú",
    que: "Qué",
    quien: "Quién",
    juego: "Juego",
    novedadesDel: "Novedades del",
    primera: "Primera ejecución: guardado el retrato inicial. A partir de la próxima sabrás qué entra y qué sale.",
    sinCambios: "Sin cambios desde la última vez.",
    leyendo: "Leyendo el portapapeles…",
    portapapelesNo: "El navegador no deja leer el portapapeles. Pega con Ctrl+V.",
    portapapelesVacio: "El portapapeles está vacío.",
    pegado: "Token pegado. Pulsa Actualizar.",
    faltaToken: 'Inicia sesión con el QR y la app se actualiza sola.',
    faltaTokenOtro: 'Inicia sesión con el QR y la app se actualiza sola.',
    tokenCaducadoAviso: 'La sesión guardada ha caducado. Inicia sesión de nuevo con el QR.',
    tokenInvalidoAviso: 'El token guardado no se puede leer. Inicia sesión de nuevo con el QR.',
    tokenBloqueadoAviso: 'Steam tiene bloqueado su fichero de cookies mientras está abierto. Inicia sesión con el QR sin cerrar nada, o cierra Steam un momento y la app lo leerá sola.',
    tokenCaducaPronto: 'La sesión caduca pronto: quedan %n% h. Puedes renovarla ya con el QR.',
    tokenCaducaMenos: 'La sesión caduca en menos de una hora. Puedes renovarla ya con el QR.',
    caducoEl: "Caducó el",
    tokenCaducadoEstado: 'Sesión caducada. Inicia sesión con el QR.',
    tokenInvalidoEstado: 'El token guardado no es válido. Inicia sesión con el QR.',
    tokenBloqueadoEstado: "Falta el token: Steam bloquea su fichero mientras está abierto.",
    guardadoActualizando: "Actualizando con la sesión de Steam…",
    consultando: "Consultando Steam. La primera vez tarda unos segundos más porque busca los nombres de los miembros…",
    listoGuardado: "Listo. Sesión de Steam válida hasta el",
    listoValido: "Listo. Token válido hasta el",
    listo: "Listo.",
    actualizadoSolo: "Actualizado automáticamente.",
    actualizarFallo: "No se pudo actualizar.",
    sinConexion: "No hay conexión con la ventana de Steam Families. Suele pasar si esa ventana se ha cerrado: cierra esta pestaña, haz doble clic en iniciar.cmd (o ejecuta iniciar.sh) y vuelve a abrirla.",
    olvidado: "Token olvidado. Si el cliente de Steam está abierto, la próxima actualización lo vuelve a leer.",
    detenida: "Interfaz detenida",
    detenidaTexto: "Puedes cerrar esta pestaña. Para volver a abrirla, doble clic en iniciar.cmd.",
    idioma: "Idioma",
    temaClaro: "Claro",
    temaOscuro: "Oscuro"
  },
  en: {
    sub: "Export your family library, split what is shared with you and spot what is new.",
    qrBoton: 'Sign in with QR',
    renovarToken: 'Sign in with QR',
    qrPreparando: 'Asking Steam for the QR code…',
    qrEscanea: 'Scan it with the Steam mobile app. Approve only the code you see here.',
    qrFallo: 'Could not sign in.',
    paso1: 'Step 1 · Sign in with Steam',
    paso1Texto: 'Press the button and scan the QR with the Steam mobile app (<b>Steam Guard</b>). Your password never goes through this program. On Windows, if Steam is closed, the app uses the client session and the QR is not needed.',
    porQue: "Where does the token come from?",
    porQue1: 'With the QR, Steam hands over the token when you approve it on your phone. It works on Windows, Linux and macOS, with Steam open or closed.',
    porQue2: 'On Windows, the app can also read it from the client cookie <code>steamLoginSecure</code>: it is decrypted on your computer with the Windows key. Only while Steam is closed.',
    porQue3: 'The token expires after about 24 hours. Steam does not allow renewing it automatically through the QR: when it expires, you scan another one.',
    paso2: "Step 2 · Update",
    tokenPlaceholder: "steamLoginSecure, or just the part after ||",
    tokenEtiqueta: "Steam token",
    pegar: "Paste",
    mostrar: "Show",
    ocultar: "Hide",
    lanzar: "Update",
    leerCliente: "Close Steam and read the token",
    leerClienteConfirm: "Steam will close for a few seconds and reopen. If a game is running, close it first. Continue?",
    leerClienteEspera: "Closing Steam and reading the token…",
    manualTitulo: "Paste the token by hand",
    manualTexto: 'Needed if the program cannot find the client, or if Steam is open, because then it will not let its file be read. Open the store in your browser, sign in, press F12 and go to <b>Application → Cookies → store.steampowered.com</b>. Copy the whole <code>steamLoginSecure</code> value: it works as is, with the SteamID and the <code>||</code> in front.',
    guardaTitulo: "What is stored and what is not",
    guarda1: "<b>The cookie never leaves your computer.</b> It is decrypted in memory to extract the token and is not sent anywhere.",
    guarda2: 'The JWT expires in 24 h. If you tick “remember”, it is stored encrypted with DPAPI in <code>%LOCALAPPDATA%\\SteamFamilies\\token.bin</code>; on Linux and macOS, with 600 permissions in <code>~/.local/share/steam-families/</code>.',
    guarda3: "Nothing is sent to any server of ours: the only connections are to Steam's API.",
    guarda4: "You can delete it whenever you want with <b>forget</b>.",
    duenosTitulo: "Owners show up as “Member 1”?",
    duenosTexto: 'Steam rate-limits name lookups when too many are requested in a row. With a <a href="https://steamcommunity.com/dev/apikey" target="_blank" rel="noopener">free API key</a> they always resolve. It is only used for this request and is not stored.',
    apiKeyPlaceholder: "Steam API key (optional)",
    apiKeyEtiqueta: "Steam API key",
    claveGuardada: "API key stored (type another to replace it)",
    recordar: "Remember the token and the API key on this computer, encrypted",
    olvidar: "forget",
    sinNombreAviso: "%n% members have no name yet. Paste a free API key and update again:",
    sinNombreUno: "1 member has no name yet. Paste a free API key and update again:",
    pedirClave: "get one here",
    actualizado: "Updated",
    viejo: "data is over a day old: update again with a new token",
    resultado: "Result",
    abrirPanel: "Open panel",
    abrirCsv: "Open shared CSV",
    abrirNovedades: "Open changes",
    descargarZip: "Download everything (ZIP)",
    historial: "History",
    pie: 'Everything runs on your computer and the Steam cookie is not sent anywhere. If you tick “remember”, the token is stored for your user only: encrypted with DPAPI on Windows, 600 permissions on Linux and macOS.',
    detener: "Stop the interface",
    juegos: "games",
    prestados: "shared with you",
    jugablesAhora: "playable now",
    horasPrestados: "hours in shared games",
    nuevo: "new",
    fuera: "gone",
    otroDueno: "new owner",
    otroMiembro: "another member",
    tu: "you",
    que: "What",
    quien: "Who",
    juego: "Game",
    novedadesDel: "Changes from",
    primera: "First run: initial snapshot saved. From the next run you will see what comes in and what goes out.",
    sinCambios: "No changes since the last run.",
    leyendo: "Reading the clipboard…",
    portapapelesNo: "The browser will not let us read the clipboard. Paste with Ctrl+V.",
    portapapelesVacio: "The clipboard is empty.",
    pegado: "Token pasted. Press Update.",
    faltaToken: 'Sign in with the QR code and the app updates by itself.',
    faltaTokenOtro: 'Sign in with the QR code and the app updates by itself.',
    tokenCaducadoAviso: 'The stored session has expired. Sign in again with the QR code.',
    tokenInvalidoAviso: 'The stored token cannot be read. Sign in again with the QR code.',
    tokenBloqueadoAviso: 'Steam keeps its cookie file locked while it is open. Sign in with the QR code without closing anything, or close Steam for a moment and the app will read it.',
    tokenCaducaPronto: 'The session expires soon: %n% h left. You can renew it now with the QR code.',
    tokenCaducaMenos: 'The session expires in less than an hour. You can renew it now with the QR code.',
    caducoEl: "Expired on",
    tokenCaducadoEstado: 'Session expired. Sign in with the QR code.',
    tokenInvalidoEstado: 'The stored token is not valid. Sign in with the QR code.',
    tokenBloqueadoEstado: "Token missing: Steam locks its file while it is open.",
    guardadoActualizando: "Updating with the Steam session…",
    consultando: "Asking Steam. The first time takes a few seconds longer while it looks up member names…",
    listoGuardado: "Done. Steam session valid until",
    listoValido: "Done. Token valid until",
    listo: "Done.",
    actualizadoSolo: "Updated automatically.",
    actualizarFallo: "Could not update.",
    sinConexion: "No connection to the Steam Families window. This usually means that window was closed: close this tab, double-click iniciar.cmd (or run iniciar.sh) and open it again.",
    olvidado: "Token forgotten. If the Steam client is open, the next update reads it again.",
    detenida: "Interface stopped",
    detenidaTexto: "You can close this tab. To open it again, double-click iniciar.cmd.",
    idioma: "Language",
    temaClaro: "Light",
    temaOscuro: "Dark"
  }
};

function idiomaInicial() {
  try {
    const guardado = localStorage.getItem("sf-idioma");
    if (guardado === "es" || guardado === "en") return guardado;
  } catch (e) {}
  const navegador = (navigator.language || "es").toLowerCase();
  return navegador.startsWith("es") ? "es" : "en";
}
let IDIOMA = idiomaInicial();
const T = clave => (TEXTOS[IDIOMA] && TEXTOS[IDIOMA][clave]) || TEXTOS.es[clave] || clave;
const LOCALE = () => IDIOMA === "es" ? "es-ES" : "en-GB";
const num = opciones => new Intl.NumberFormat(LOCALE(), opciones || {});
const fmt = n => num().format(n);
const fmtHoras = n => num({minimumFractionDigits: 1, maximumFractionDigits: 1}).format(n);
const fechaHora = s => {
  const m = /^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})/.exec(s || "");
  return m ? m[3] + "/" + m[2] + "/" + m[1] + " " + m[4] + ":" + m[5] : (s || "");
};

const $ = id => document.getElementById(id);
const CLAVE_TEMA = "sf-tema";
let TEMA = document.documentElement.dataset.tema === "claro" ? "claro" : "oscuro";
let TEMA_MANUAL = false;
try { TEMA_MANUAL = !!localStorage.getItem(CLAVE_TEMA); } catch (e) {}

function aplicaTema() {
  document.documentElement.dataset.tema = TEMA;
  const boton = $("tema");
  boton.textContent = TEMA === "claro" ? T("temaOscuro") : T("temaClaro");
  boton.setAttribute("aria-label", boton.textContent);
}
let ULTIMO = null;
let ULTIMA_FECHA = null;
let OCUPADO = false;
let VISIBLE = false;
let HAY_TOKEN = false;
let BLOQUEADO = false;
let CERRAR_STEAM = false;
let ESTADO = {clave: "", extra: "", texto: "", error: false};

function pintaEstado() {
  const el = $("estado");
  el.className = ESTADO.error ? "error" : "";
  el.textContent = ESTADO.clave ? T(ESTADO.clave) + (ESTADO.extra ? " " + ESTADO.extra : "") : ESTADO.texto;
}
function ponEstado(clave, extra) {
  ESTADO = {clave, extra: extra || "", texto: "", error: false};
  pintaEstado();
}
function ponError(texto) {
  ESTADO = {clave: "", extra: "", texto, error: true};
  pintaEstado();
}

function muestraAvisoToken(estado) {
  const caja = $("avisoToken");
  const boton = $("leerCliente");
  if (!estado || (!estado.bloqueado && !estado.guardado) ||
      (!estado.bloqueado && !estado.caducado && estado.motivo !== "pronto")) {
    caja.hidden = true;
    boton.hidden = true;
    $("avisoTokenTexto").textContent = "";
    return;
  }
  caja.hidden = false;
  boton.hidden = !(estado.bloqueado && (estado.cerrar_steam || CERRAR_STEAM));
  if (estado.bloqueado) {
    $("avisoTokenTexto").textContent = T("tokenBloqueadoAviso");
  } else if (estado.caducado) {
    const clave = estado.motivo === "invalido" ? "tokenInvalidoAviso" : "tokenCaducadoAviso";
    const fecha = estado.caduca ? " " + T("caducoEl") + " " + estado.caduca + "." : "";
    $("avisoTokenTexto").textContent = T(clave) + fecha;
  } else if (estado.horas > 0) {
    $("avisoTokenTexto").textContent = T("tokenCaducaPronto").replace("%n%", estado.horas);
  } else {
    $("avisoTokenTexto").textContent = T("tokenCaducaMenos");
  }
}

let sondeo = null;
function empiezaSondeo() {
  if (sondeo) return;
  sondeo = setInterval(async () => {
    try {
      const r = await fetch("/api/progreso");
      const d = await r.json();
      if (d.activo && d.texto) {
        $("estado").className = "";
        $("estado").textContent = d.texto;
      }
    } catch (e) {}
  }, 700);
}
function paraSondeo() {
  if (sondeo) {
    clearInterval(sondeo);
    sondeo = null;
  }
}

function aplicaIdioma() {
  document.documentElement.lang = IDIOMA;
  document.querySelectorAll("[data-t]").forEach(el => { el.textContent = T(el.dataset.t); });
  document.querySelectorAll("[data-th]").forEach(el => { el.innerHTML = T(el.dataset.th); });
  document.querySelectorAll("[data-tp]").forEach(el => { el.placeholder = T(el.dataset.tp); });
  document.querySelectorAll("[data-ta]").forEach(el => { el.setAttribute("aria-label", T(el.dataset.ta)); });
  document.querySelectorAll("[data-idioma]").forEach(b => {
    b.setAttribute("aria-pressed", String(b.dataset.idioma === IDIOMA));
  });
  $("ver").textContent = VISIBLE ? T("ocultar") : T("mostrar");
  aplicaTema();
  pintaEstado();
  if (ULTIMO) pintar(ULTIMO);
}

document.querySelectorAll("[data-idioma]").forEach(b => b.addEventListener("click", () => {
  IDIOMA = b.dataset.idioma;
  try { localStorage.setItem("sf-idioma", IDIOMA); } catch (e) {}
  aplicaIdioma();
}));
$("tema").addEventListener("click", () => {
  TEMA = TEMA === "claro" ? "oscuro" : "claro";
  TEMA_MANUAL = true;
  try { localStorage.setItem(CLAVE_TEMA, TEMA); } catch (e) {}
  aplicaTema();
});
if (window.matchMedia) {
  const consultaTema = matchMedia("(prefers-color-scheme: light)");
  const cambiaTema = e => {
    if (TEMA_MANUAL) return;
    TEMA = e.matches ? "claro" : "oscuro";
    aplicaTema();
  };
  if (consultaTema.addEventListener) consultaTema.addEventListener("change", cambiaTema);
  else if (consultaTema.addListener) consultaTema.addListener(cambiaTema);
}

$("ver").addEventListener("click", () => {
  const t = $("token");
  VISIBLE = !VISIBLE;
  t.type = VISIBLE ? "text" : "password";
  $("ver").textContent = VISIBLE ? T("ocultar") : T("mostrar");
});

$("pegar").addEventListener("click", async () => {
  ponEstado("leyendo");
  let t = "";
  try {
    t = await Promise.race([
      navigator.clipboard.readText(),
      new Promise((_, rej) => setTimeout(() => rej(new Error("timeout")), 3000))
    ]);
  } catch (e) {
    ponError(T("portapapelesNo"));
    return;
  }
  if (!t || !t.trim()) { ponEstado("portapapelesVacio"); return; }
  $("token").value = t.trim();
  $("token").type = "password";
  VISIBLE = false;
  $("ver").textContent = T("mostrar");
  ponEstado("pegado");
});

$("leerCliente").addEventListener("click", async () => {
  if (!confirm(T("leerClienteConfirm"))) return;
  const boton = $("leerCliente");
  boton.disabled = true;
  boton.hidden = true;
  ponEstado("leerClienteEspera");
  try {
    const r = await fetch("/api/leer-cliente", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({idioma: IDIOMA})
    });
    const d = await r.json();
    if (!d.ok) { ponError(d.error || T("actualizarFallo")); return; }
    HAY_TOKEN = true;
    BLOQUEADO = false;
    muestraAvisoToken({guardado: true, motivo: "ok"});
    await lanzar(true);
  } catch (e) {
    ponError(T("sinConexion") + " (" + e.message + ")");
  } finally {
    boton.disabled = false;
  }
});

function pintar(d) {
  ULTIMO = d;
  ULTIMA_FECHA = d.actualizado || ULTIMA_FECHA;
  $("resultado").hidden = false;
  $("tarjetas").innerHTML =
    '<div class="tarjeta"><b>' + fmt(d.juegos) + '</b><span>' + T("juegos") + '</span></div>' +
    '<div class="tarjeta"><b>' + fmt(d.prestados) + '</b><span>' + T("prestados") + '</span></div>' +
    '<div class="tarjeta"><b>' + fmt(d.jugables) + '</b><span>' + T("jugablesAhora") + '</span></div>' +
    '<div class="tarjeta"><b>' + fmtHoras(d.horas) + '</b><span>' + T("horasPrestados") + '</span></div>';

  const aviso = $("avisoNombres");
  if (d.sin_nombre) {
    const texto = d.sin_nombre === 1 ? T("sinNombreUno") : T("sinNombreAviso").replace("%n%", d.sin_nombre);
    aviso.innerHTML = '<p class="nota">' + texto + ' ' +
      '<a href="https://steamcommunity.com/dev/apikey" target="_blank" rel="noopener">' +
      T("pedirClave") + '</a></p>';
  } else {
    aviso.innerHTML = "";
  }

  const cuando = $("actualizado");
  if (d.actualizado) {
    const f = new Date(d.actualizado);
    if (!isNaN(f)) {
      const horas = (Date.now() - f.getTime()) / 3600000;
      cuando.textContent = T("actualizado") + " " + f.toLocaleString(LOCALE(), {year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit"});
      cuando.className = horas > 24 ? "viejo" : "";
      if (horas > 24) cuando.textContent += " — " + T("viejo");
    } else {
      cuando.textContent = "";
      cuando.className = "";
    }
  } else {
    cuando.textContent = "";
    cuando.className = "";
  }

  const ev = d.novedades || [];
  const caja = $("novedades");
  caja.replaceChildren();
  if (!d.primera && ev.length) {
    const titulo = document.createElement("p");
    titulo.style.cssText = "margin:14px 0 0;color:var(--suave);font-size:13px";
    titulo.textContent = T("novedadesDel") + " " + fechaHora(d.fecha_novedades);

    const tabla = document.createElement("table");
    const thead = document.createElement("thead");
    const fila = document.createElement("tr");
    [T("juego"), T("que"), T("quien")].forEach(texto => {
      const th = document.createElement("th");
      th.textContent = texto;
      fila.appendChild(th);
    });
    thead.appendChild(fila);

    const tbody = document.createElement("tbody");
    ev.slice(0, 40).forEach(e => {
      const etiqueta = e.evento === "nuevo" ? T("nuevo") : (e.evento === "fuera" ? T("fuera") : T("otroDueno"));
      const clase = e.evento === "nuevo" ? "si" : "no";
      let quien = e.quien || (e.propio ? T("tu") : T("otroMiembro"));
      const miembro = /^Miembro (\d+)$/.exec(quien);
      if (miembro && IDIOMA === "en") quien = "Member " + miembro[1];

      const tr = document.createElement("tr");
      const td1 = document.createElement("td");
      td1.textContent = e.nombre;
      const td2 = document.createElement("td");
      td2.className = clase;
      td2.textContent = etiqueta;
      const td3 = document.createElement("td");
      td3.className = "quien";
      td3.textContent = quien;
      tr.append(td1, td2, td3);
      tbody.appendChild(tr);
    });

    tabla.append(thead, tbody);
    caja.append(titulo, tabla);
  } else if (d.primera) {
    const p = document.createElement("p");
    p.style.cssText = "margin:14px 0 0;color:var(--suave)";
    p.textContent = T("primera");
    caja.appendChild(p);
  } else {
    const p = document.createElement("p");
    p.style.cssText = "margin:14px 0 0;color:var(--suave)";
    p.textContent = T("sinCambios");
    caja.appendChild(p);
  }
}

async function cargar() {
  try {
    const r = await fetch("/api/estado");
    const d = await r.json();
    if (d && d.juegos) pintar(d);
  } catch (e) {}
}

function pideSesion() {
  // La vía principal es el QR; el pegado a mano sigue plegado debajo.
  $("qrIniciar").focus();
}

async function lanzar(auto) {
  const token = $("token").value.trim();
  if (!token && !HAY_TOKEN) { ponEstado(CERRAR_STEAM ? "faltaToken" : "faltaTokenOtro"); pideSesion(); return; }
  $("lanzar").disabled = true;
  OCUPADO = true;
  ponEstado(auto ? "guardadoActualizando" : "consultando");
  empiezaSondeo();
  try {
    const r = await fetch("/api/actualizar", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({token, api_key: $("apikey").value.trim(), guardar: $("recordar").checked, idioma: IDIOMA})
    });
    const d = await r.json();
    paraSondeo();
    if (!d.ok) {
      ponError(d.error || T("actualizarFallo"));
      if (d.codigo === "token_caducado" || d.codigo === "token_invalido") {
        HAY_TOKEN = false;
        muestraAvisoToken({
          guardado: true,
          caducado: true,
          motivo: d.codigo === "token_invalido" ? "invalido" : "caducado"
        });
        pideSesion();
      } else if (d.codigo === "token_bloqueado") {
        HAY_TOKEN = false;
        BLOQUEADO = true;
        muestraAvisoToken({bloqueado: true});
        pideSesion();
      } else if (d.codigo === "token_ausente") {
        pideSesion();
      }
      return;
    }
    if (!$("recordar").checked) {
      $("token").value = "";
      HAY_TOKEN = TOKEN_SESION;
    } else {
      HAY_TOKEN = true;
    }
    if (d.token) muestraAvisoToken(d.token);
    BLOQUEADO = !!(d.token && d.token.bloqueado);
    if (d.caduca) {
      ponEstado($("recordar").checked ? "listoGuardado" : "listoValido", d.caduca + ".");
    } else {
      ponEstado("listo");
    }
    pintar(d);
  } catch (e) {
    ponError(T("sinConexion") + " (" + e.message + ")");
  } finally {
    paraSondeo();
    OCUPADO = false;
    $("lanzar").disabled = false;
  }
}
$("lanzar").addEventListener("click", () => lanzar(false));
$("token").addEventListener("keydown", e => {
  if (e.key === "Enter") {
    e.preventDefault();
    lanzar(false);
  }
});

let QRSONDEO = null;
let QRGUARDA = true;
let TOKEN_SESION = false;
async function qrInicia() {
  $("qrIniciar").disabled = true;
  QRGUARDA = $("recordar").checked;
  $("qrCaja").hidden = false;
  $("qrImagen").innerHTML = "";
  $("qrTexto").textContent = T("qrPreparando");
  try {
    await fetch("/api/qr/iniciar", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({idioma: IDIOMA, guardar: QRGUARDA})});
  } catch (e) {}
  if (QRSONDEO) clearInterval(QRSONDEO);
  QRSONDEO = setInterval(qrSondea, 2000);
  qrSondea();
}

async function qrSondea() {
  try {
    const r = await fetch("/api/qr");
    const d = await r.json();
    if (d.estado === "esperando") {
      if (d.svg) $("qrImagen").innerHTML = d.svg;
      $("qrTexto").textContent = T("qrEscanea");
      return;
    }
    clearInterval(QRSONDEO);
    QRSONDEO = null;
    $("qrIniciar").disabled = false;
    $("qrImagen").innerHTML = "";
    if (d.estado === "ok") {
      $("qrCaja").hidden = true;
      HAY_TOKEN = true;
      TOKEN_SESION = !QRGUARDA;
      $("recordar").checked = QRGUARDA;
      muestraAvisoToken({guardado: false});
      await lanzar(true);
    } else if (d.estado === "error") {
      $("qrTexto").textContent = T("qrFallo") + (d.mensaje ? " (" + d.mensaje + ")" : "");
    } else {
      $("qrCaja").hidden = true;
    }
  } catch (e) {}
}

$("qrIniciar").addEventListener("click", qrInicia);
$("renovarToken").addEventListener("click", e => {
  e.preventDefault();
  qrInicia();
  $("qrIniciar").scrollIntoView({behavior: "smooth", block: "center"});
});

$("olvidar").addEventListener("click", async e => {
  e.preventDefault();
  try { await fetch("/api/olvidar", {method: "POST", headers: {"Content-Type": "application/json"}, body: "{}"}); } catch (x) {}
  $("token").value = "";
  HAY_TOKEN = false;
  TOKEN_SESION = false;
  muestraAvisoToken({guardado: false});
  ponEstado("olvidado");
});

async function cargaClave() {
  try {
    const r = await fetch("/api/clave");
    const d = await r.json();
    if (d && d.guardada) $("apikey").placeholder = T("claveGuardada");
  } catch (e) {}
}

async function arranque() {
  await cargaClave();
  try {
    const r = await fetch("/api/token");
    const d = await r.json();
    muestraAvisoToken(d);
    BLOQUEADO = !!(d && d.bloqueado);
    CERRAR_STEAM = !!(d && d.cerrar_steam);
    if (d && d.bloqueado) {
      HAY_TOKEN = false;
      ponEstado("tokenBloqueadoEstado");
      pideSesion();
    } else if (d && d.guardado && d.caducado) {
      HAY_TOKEN = false;
      ponEstado(d.motivo === "invalido" ? "tokenInvalidoEstado" : "tokenCaducadoEstado");
      pideSesion();
    } else if (d && d.guardado) {
      HAY_TOKEN = true;
      $("recordar").checked = true;
      await lanzar(true);
    }
  } catch (e) {}
  await cargar();
}

$("detener").addEventListener("click", async e => {
  e.preventDefault();
  try { await fetch("/api/detener", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({idioma: IDIOMA})}); } catch (x) {}
  document.body.innerHTML = '<main><h1>' + T("detenida") + '</h1><p class="sub">' + T("detenidaTexto") + '</p></main>';
});

async function vigila() {
  if (OCUPADO) return;
  try {
    const r = await fetch("/api/estado");
    const d = await r.json();
    if (d && d.ok && d.actualizado && d.actualizado !== ULTIMA_FECHA) {
      pintar(d);
      ponEstado("actualizadoSolo");
    }
  } catch (e) {}
}
setInterval(vigila, 30000);

async function vigilaToken() {
  if (OCUPADO) return;
  try {
    const r = await fetch("/api/token");
    const d = await r.json();
    muestraAvisoToken(d);
    const antes = BLOQUEADO;
    BLOQUEADO = !!(d && d.bloqueado);
    CERRAR_STEAM = !!(d && d.cerrar_steam);
    if (antes && !BLOQUEADO && d && d.guardado && !d.caducado) {
      // Steam se ha cerrado y su token ya se puede leer: se actualiza sola.
      HAY_TOKEN = true;
      await lanzar(true);
      return;
    }
    if (HAY_TOKEN && d && d.guardado && d.caducado) {
      HAY_TOKEN = false;
      ponEstado(d.motivo === "invalido" ? "tokenInvalidoEstado" : "tokenCaducadoEstado");
    }
  } catch (e) {}
}
setInterval(vigilaToken, 60000);

aplicaIdioma();
arranque();
</script>
</body>
</html>
"""




def main(argv=None):
    p = argparse.ArgumentParser(
        description="Export the Steam family library and detect what is new.")
    p.add_argument("--datos", default=".",
                   help="data folder (the current one by default)")
    p.add_argument("--token", default="",
                   help="Steam session token; otherwise the stored one or the Steam client session")
    p.add_argument("--login-qr", action="store_true",
                   help="sign in by approving a QR code in the Steam mobile app")
    p.add_argument("--api-key", default="",
                   help="optional Steam API key for member names")
    p.add_argument("--exportar", action="store_true",
                   help="export without opening the interface")
    p.add_argument("--panel", action="store_true", help="only regenerate the dashboard")
    p.add_argument("--include-free", action="store_true", help="include free-to-play games")
    p.add_argument("--include-non-games", action="store_true",
                   help="include tools and demos")
    p.add_argument("--sin-nombres", action="store_true",
                   help="do not look up member aliases")
    p.add_argument("--sin-historial", action="store_true",
                   help="do not touch the snapshot or the changelog")
    p.add_argument("--sin-precios", action="store_true", help="do not query the store")
    p.add_argument("--puerto", type=int, default=8087, help="port for the interface")
    p.add_argument("--cada", type=float, default=None,
                   help="hours between automatic updates (0 disables it; "
                        "the saved value or 6 by default)")
    p.add_argument("--sin-navegador", action="store_true", help="do not open the browser")
    p.add_argument("--version", action="version", version=f"Steam Families {VERSION}")
    args = p.parse_args(argv)

    for flujo in (sys.stdout, sys.stderr):
        try:
            flujo.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    if args.login_qr:
        return iniciar_sesion_qr()

    if args.panel:
        try:
            datos = carpeta(args.datos)
            candado = bloquear_datos(datos)
        except SystemExit as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        try:
            resumen = generar_panel(datos)
        except SystemExit as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        finally:
            liberar_datos(candado)
        print(tr(f"panel con {resumen['juegos']} juegos y {resumen['prestados']} prestados",
                 f"dashboard with {resumen['juegos']} games and {resumen['prestados']} borrowed"))
        return 0

    token = normaliza_token(args.token or os.environ.get("STEAM_WEBAPI_TOKEN", ""))
    if args.exportar or token:
        if not token:
            token = leer_token() or ""
        if not token:
            if _cookies_bloqueadas():
                print(tr("error: Steam tiene bloqueado su fichero de cookies mientras está abierto. "
                         "Inicia sesión con --login-qr, ciérralo un momento o pasa --token.",
                         "error: Steam locks its cookie file while it is open. "
                         "Sign in with --login-qr, close it for a moment or pass --token."), file=sys.stderr)
            else:
                print(tr("error: no hay token. Inicia sesión con --login-qr "
                         "o pasa --token.",
                         "error: no token. Sign in with --login-qr or pass --token."),
                      file=sys.stderr)
            return 1
        candado = None
        try:
            datos = carpeta(args.datos)
            candado = bloquear_datos(datos)
            resumen = exportar(datos, token, args.api_key, args.include_free,
                               args.include_non_games, not args.sin_nombres,
                               not args.sin_historial, not args.sin_precios)
            panel = generar_panel(datos)
        except SystemExit as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        except OSError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        finally:
            liberar_datos(candado)
        print(tr(f"grupo {resumen['grupo']['nombre']} ({resumen['grupo']['miembros']} miembros)",
                 f"group {resumen['grupo']['nombre']} ({resumen['grupo']['miembros']} members)"))
        tuyos = resumen["juegos"] - resumen["prestados"]
        print(tr(f"{resumen['juegos']} juegos | {tuyos} tuyos | {resumen['prestados']} prestados",
                 f"{resumen['juegos']} games | {tuyos} owned | {resumen['prestados']} borrowed"))
        if resumen["primera"]:
            print(tr("primera ejecución: guardado el retrato inicial, sin novedades",
                     "first run: baseline saved, nothing new yet"))
        else:
            nuevos = sum(1 for e in resumen["eventos"] if e["evento"] == "nuevo")
            fuera = sum(1 for e in resumen["eventos"] if e["evento"] == "fuera")
            print(tr(f"novedades: {nuevos} nuevos, {fuera} fuera",
                     f"changes: {nuevos} new, {fuera} gone"))
        print(tr(f"panel con {panel['juegos']} juegos",
                 f"dashboard with {panel['juegos']} games"))
        return 0

    return interfaz(args)


def interfaz(args):
    datos = carpeta_de_datos(args.datos)
    candado = bloquear_datos(datos)

    Handler.datos = datos
    servidor = None
    for puerto in range(args.puerto, args.puerto + 12):
        try:
            servidor = Servidor(("127.0.0.1", puerto), Handler)
            break
        except OSError:
            continue
    if servidor is None:
        print(tr(f"No he encontrado un puerto libre entre {args.puerto} y {args.puerto + 11}. "
                 "Cierra la otra ventana de Steam Families.",
                 f"No free port between {args.puerto} and {args.puerto + 11}. "
                 "Close the other Steam Families window."), file=sys.stderr)
        liberar_datos(candado)
        return 1

    Handler.servidor = servidor
    cada = args.cada
    if cada is None:
        guardado = leer_ajustes(datos)
        cada = 6.0 if guardado is None else guardado
    Handler.cada = cada
    threading.Thread(target=actualizacion_periodica,
                     args=(datos, lambda: Handler.cada * 3600),
                     daemon=True).start()
    url = f"http://127.0.0.1:{servidor.server_address[1]}/"
    print(tr(f"Datos: {datos}", f"Data: {datos}"))
    print(tr(f"Interfaz: {url}", f"Interface: {url}"))
    print(tr("Cierra esta ventana (o pulsa Detener en la página) para terminar.",
             "Close this window (or press Stop on the page) to finish."))
    if not args.sin_navegador:
        def abrir():
            try:
                webbrowser.open(url)
            except Exception:
                pass
        threading.Timer(0.6, abrir).start()
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
    except OSError as e:
        print(tr(f"El servidor se ha parado: {e}",
                 f"The server has stopped: {e}"), file=sys.stderr)
        return 1
    finally:
        servidor.server_close()
        liberar_datos(candado)
    return 0


if __name__ == "__main__":
    sys.exit(main())






