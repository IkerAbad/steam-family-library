"""Pruebas que solo tienen sentido en Windows.

Se ejecutan en el workflow de Windows:

    python -m unittest discover -s pruebas_plataforma -p "test_windows.py" -v
"""

import base64
import ctypes
import json
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

RAIZ = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

import steam_families as sfl  # noqa: E402


def jwt(exp, sub="76561198000000000"):
    carga = base64.urlsafe_b64encode(
        json.dumps({"exp": exp, "sub": sub}).encode()).decode().rstrip("=")
    return "x." + carga + ".y"


def cifrar_gcm(clave, nonce, claro):
    """AES-256-GCM con CNG, en sentido contrario a `sfl._aes_gcm`."""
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
    bcrypt.BCryptEncrypt.restype = ctypes.c_long
    bcrypt.BCryptEncrypt.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
        ctypes.POINTER(sfl._AUTH_INFO), ctypes.c_void_p, ctypes.c_ulong,
        ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong), ctypes.c_ulong]
    bcrypt.BCryptDestroyKey.argtypes = [ctypes.c_void_p]
    bcrypt.BCryptCloseAlgorithmProvider.argtypes = [ctypes.c_void_p, ctypes.c_ulong]

    algoritmo = ctypes.c_void_p()
    assert bcrypt.BCryptOpenAlgorithmProvider(
        ctypes.byref(algoritmo), "AES", None, 0) == 0
    try:
        modo = ctypes.create_unicode_buffer("ChainingModeGCM")
        assert bcrypt.BCryptSetProperty(
            algoritmo, "ChainingMode", ctypes.cast(modo, ctypes.c_void_p),
            ctypes.sizeof(modo), 0) == 0
        secreto = ctypes.create_string_buffer(clave, len(clave))
        llave = ctypes.c_void_p()
        assert bcrypt.BCryptGenerateSymmetricKey(
            algoritmo, ctypes.byref(llave), None, 0,
            ctypes.cast(secreto, ctypes.c_void_p), len(clave), 0) == 0
        try:
            b_nonce = ctypes.create_string_buffer(nonce, len(nonce))
            etiqueta = ctypes.create_string_buffer(16)
            info = sfl._AUTH_INFO()
            info.cbSize = ctypes.sizeof(sfl._AUTH_INFO)
            info.dwInfoVersion = 1
            info.pbNonce = ctypes.cast(b_nonce, ctypes.POINTER(ctypes.c_ubyte))
            info.cbNonce = len(nonce)
            info.pbTag = ctypes.cast(etiqueta, ctypes.POINTER(ctypes.c_ubyte))
            info.cbTag = 16
            entrada = ctypes.create_string_buffer(claro, len(claro))
            salida = ctypes.create_string_buffer(len(claro))
            escrito = ctypes.c_ulong(0)
            assert bcrypt.BCryptEncrypt(
                llave, ctypes.cast(entrada, ctypes.c_void_p), len(claro),
                ctypes.byref(info), None, 0, ctypes.cast(salida, ctypes.c_void_p),
                len(claro), ctypes.byref(escrito), 0) == 0
            return salida.raw[:escrito.value] + etiqueta.raw
        finally:
            bcrypt.BCryptDestroyKey(llave)
    finally:
        bcrypt.BCryptCloseAlgorithmProvider(algoritmo, 0)


def cache_falsa(raiz, token, clave, host="store.steampowered.com"):
    """Escribe un Local State y una base de cookies como los del cliente."""
    estado = {"os_crypt": {"encrypted_key": base64.b64encode(
        b"DPAPI" + sfl._proteger(clave)).decode()}}
    (raiz / "Local State").write_text(json.dumps(estado), encoding="utf-8")
    red = raiz / "Default" / "Network"
    red.mkdir(parents=True)
    con = sqlite3.connect(str(red / "Cookies"))
    try:
        con.execute("create table cookies (host_key text, name text, encrypted_value blob)")
        nonce = b"n" * 12
        valor = b"v10" + nonce + cifrar_gcm(clave, nonce, token.encode())
        con.execute(
            "insert into cookies (host_key, name, encrypted_value) values (?, ?, ?)",
            (host, "steamLoginSecure", valor))
        con.commit()
    finally:
        con.close()
    return lambda: [raiz]


class PruebaWindows(unittest.TestCase):
    def test_rechaza_comilla_colada(self):
        with self.assertRaises(SystemExit):
            sfl.carpeta('C:\\una\\ruta"')

    def test_guardar_leer_y_olvidar(self):
        with tempfile.TemporaryDirectory() as tmp:
            original = sfl.ruta_token
            sfl.ruta_token = lambda: pathlib.Path(tmp) / "token.bin"
            try:
                tok = jwt(2000000000)
                self.assertTrue(sfl.guardar_token(tok))
                with mock.patch.object(sfl, "token_del_cliente", return_value=None):
                    self.assertEqual(sfl.leer_token(), tok)
                    estado = sfl.estado_token()
                self.assertTrue(estado["guardado"])
                self.assertFalse(estado["caducado"])
                sfl.olvidar_token()
                with mock.patch.object(sfl, "token_del_cliente", return_value=None):
                    self.assertIsNone(sfl.leer_token())
            finally:
                sfl.ruta_token = original

    def test_no_carga_un_token_caducado(self):
        with tempfile.TemporaryDirectory() as tmp:
            original = sfl.ruta_token
            sfl.ruta_token = lambda: pathlib.Path(tmp) / "token.bin"
            try:
                sfl.guardar_token(jwt(1000000000))
                with mock.patch.object(sfl, "token_del_cliente", return_value=None):
                    self.assertIsNone(sfl.leer_token())
                    estado = sfl.estado_token()
                self.assertTrue(estado["guardado"])
                self.assertTrue(estado["caducado"])
            finally:
                sfl.ruta_token = original


class PruebaTokenDelCliente(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.raiz = pathlib.Path(self.tmp.name)
        self.clave = bytes(range(32))
        self.cliente = sfl._rutas_cache
        self.ruta = sfl.ruta_token

    def tearDown(self):
        sfl._rutas_cache = self.cliente
        sfl.ruta_token = self.ruta
        self.tmp.cleanup()

    def test_lee_la_cookie_y_devuelve_el_jwt(self):
        tok = jwt(2000000000)
        cache = cache_falsa(self.raiz, "76561198000000000||" + tok, self.clave)
        sfl._rutas_cache = cache
        self.assertEqual(sfl.token_del_cliente(), tok)

    def test_acepta_la_cookie_de_otro_host_de_steam(self):
        tok = jwt(2000000000)
        cache = cache_falsa(self.raiz, "76561198000000000||" + tok, self.clave,
                            host="steamcommunity.com")
        sfl._rutas_cache = cache
        self.assertEqual(sfl.token_del_cliente(), tok)

    def test_ignora_una_caducada(self):
        tok = jwt(1000000000)
        cache = cache_falsa(self.raiz, "76561198000000000||" + tok, self.clave)
        sfl._rutas_cache = cache
        self.assertIsNone(sfl.token_del_cliente())

    def test_estado_dice_que_viene_del_cliente(self):
        tok = jwt(2000000000)
        cache = cache_falsa(self.raiz, "76561198000000000||" + tok, self.clave)
        sfl._rutas_cache = cache
        sfl.ruta_token = lambda: self.raiz / "token.bin"
        estado = sfl.estado_token()
        self.assertTrue(estado["guardado"])
        self.assertFalse(estado["caducado"])
        self.assertEqual(estado["origen"], "cliente")

    def test_leer_token_usa_el_cliente_sin_guardarlo(self):
        tok = jwt(2000000000)
        cache = cache_falsa(self.raiz, "76561198000000000||" + tok, self.clave)
        sfl._rutas_cache = cache
        sfl.ruta_token = lambda: self.raiz / "token.bin"
        self.assertEqual(sfl.leer_token(), tok)
        self.assertFalse((self.raiz / "token.bin").exists())

    def test_sin_cache_no_hay_token(self):
        sfl._rutas_cache = lambda: []
        self.assertIsNone(sfl.token_del_cliente())


if __name__ == "__main__":
    unittest.main()
