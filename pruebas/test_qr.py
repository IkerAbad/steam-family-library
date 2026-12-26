"""Inicio de sesión por QR: codificador, espera de la aprobación y SteamID.

    python -m unittest discover -s pruebas -v
"""

import base64
import json
import pathlib
import sys
import unittest
from unittest import mock

RAIZ = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

import steam_families as sf  # noqa: E402

try:
    import cv2
    import numpy as np
except ImportError:
    cv2 = None

URL = "https://s.team/q/1/15753438555509803115"


def _jwt(sub="76561198000000000"):
    def b(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{b({'alg': 'none'})}.{b({'sub': sub})}.{'x' * 43}"


class PruebaCodificador(unittest.TestCase):
    def test_forma(self):
        m = sf.qr_matriz(URL)
        self.assertEqual(len(m), 29)  # versión 3
        self.assertEqual({len(f) for f in m}, {29})
        for r0, c0 in ((0, 0), (0, 22), (22, 0)):
            self.assertTrue(m[r0][c0] and m[r0 + 3][c0 + 3])
            self.assertFalse(m[r0 + 1][c0 + 1])

    def test_texto_largo(self):
        with self.assertRaises(ValueError):
            sf.qr_matriz("x" * 200)

    def test_svg_y_texto(self):
        svg = sf.qr_svg("https://s.team/q/1/1")
        self.assertTrue(svg.startswith("<svg") and "<path" in svg)
        self.assertIn("\n", sf.qr_texto("https://s.team/q/1/1"))

    @unittest.skipUnless(cv2, "hace falta opencv-python para leer el QR")
    def test_se_lee_con_opencv(self):
        for texto in (URL, "a", "hola mundo", "y" * 100):
            m = sf.qr_matriz(texto)
            n, k, q = len(m), 8, 4
            img = np.full(((n + 2 * q) * k,) * 2, 255, np.uint8)
            for r in range(n):
                for c in range(n):
                    if m[r][c]:
                        img[(r + q) * k:(r + q + 1) * k, (c + q) * k:(c + q + 1) * k] = 0
            valor, _, _ = cv2.QRCodeDetector().detectAndDecode(img)
            self.assertEqual(valor, texto)


class PruebaEspera(unittest.TestCase):
    def test_steamid_sin_validar(self):
        self.assertEqual(sf.steamid_del_token_sin_validar(_jwt()), "76561198000000000")

    def test_devuelve_el_token_al_aprobar(self):
        respuestas = iter([{}, OSError("corte"), {"access_token": "tok"}])

        def falso(servicio, campos):
            r = next(respuestas)
            if isinstance(r, Exception):
                raise r
            return r

        with mock.patch.object(sf, "api_post", falso):
            self.assertEqual(sf.qr_esperar("1", "r", espera=5, intervalo=0), "tok")

    def test_caduca(self):
        with mock.patch.object(sf, "api_post", lambda s, c: {}):
            with self.assertRaises(OSError):
                sf.qr_esperar("1", "r", espera=0.05, intervalo=0.01)


class _Resp:
    def __init__(self, cuerpo):
        self._c = json.dumps(cuerpo).encode()

    def read(self):
        return self._c

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class PruebaLlamadas(unittest.TestCase):
    def test_qr_iniciar_valido_e_invalido(self):
        ok = {"challenge_url": URL, "client_id": "1", "request_id": "r"}
        with mock.patch.object(sf, "api_post", lambda s, c: ok):
            self.assertEqual(sf.qr_iniciar(), (URL, "1", "r"))
        with mock.patch.object(sf, "api_post", lambda s, c: {}):
            with self.assertRaises(OSError):
                sf.qr_iniciar()

    def test_api_post_errores(self):
        import urllib.error
        con = mock.patch.object(sf.urllib.request, "urlopen")
        with con as u:
            u.side_effect = urllib.error.HTTPError("x", 500, "e", {}, None)
            with self.assertRaises(OSError):
                sf.api_post("S", {})
            u.side_effect = urllib.error.URLError("sin red")
            with self.assertRaises(OSError):
                sf.api_post("S", {})
            u.side_effect = None
            u.return_value = _Resp({"response": {"a": 1}})
            self.assertEqual(sf.api_post("S", {"k": "v"}), {"a": 1})

    def test_mostrar_qr_imprime_la_direccion(self):
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            sf.mostrar_qr(URL)
            sf.mostrar_qr("x" * 300)  # no cabe: solo la dirección
        self.assertIn(URL, buf.getvalue())

    def test_login_por_linea_de_comandos(self):
        import io
        import tempfile
        from contextlib import redirect_stdout, redirect_stderr
        jwt = _jwt()
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(sf, "ruta_token", lambda: pathlib.Path(d) / "t.bin"), \
                mock.patch.object(sf, "qr_iniciar", lambda: (URL, "1", "r")), \
                mock.patch.object(sf, "qr_esperar", lambda *a, **k: jwt), \
                mock.patch.object(sf, "api_get_simple") as g:
            g.side_effect = [{"family_groupid": "9"}, {"apps": [1, 2, 3]}]
            salida = io.StringIO()
            with redirect_stdout(salida):
                self.assertEqual(sf.iniciar_sesion_qr(), 0)
            self.assertIn("3 apps", salida.getvalue())
            self.assertEqual(sf.leer_token() is None, True)  # jwt sin exp: no es válido

            # sin grupo familiar
            g.side_effect = [{}]
            salida = io.StringIO()
            with redirect_stdout(salida):
                self.assertEqual(sf.iniciar_sesion_qr(), 0)
            self.assertIn("no tiene grupo", salida.getvalue())

            # Steam rechaza el token
            import urllib.error
            g.side_effect = urllib.error.HTTPError("x", 401, "no", {}, None)
            salida = io.StringIO()
            with redirect_stdout(salida):
                self.assertEqual(sf.iniciar_sesion_qr(), 0)
            self.assertIn("401", salida.getvalue())

            # fallo de red al comprobar
            g.side_effect = RuntimeError("boom")
            salida = io.StringIO()
            with redirect_stdout(salida):
                self.assertEqual(sf.iniciar_sesion_qr(), 0)
            self.assertIn("No se pudo comprobar", salida.getvalue())

            # el QR no se aprueba
            with mock.patch.object(sf, "qr_esperar", side_effect=OSError("tarde")):
                err = io.StringIO()
                with redirect_stderr(err), redirect_stdout(io.StringIO()):
                    self.assertEqual(sf.iniciar_sesion_qr(), 1)
                self.assertIn("tarde", err.getvalue())

            # no se puede guardar
            with mock.patch.object(sf, "guardar_token", lambda t: False):
                err = io.StringIO()
                with redirect_stderr(err), redirect_stdout(io.StringIO()):
                    self.assertEqual(sf.iniciar_sesion_qr(), 1)

    def test_api_get_simple(self):
        with mock.patch.object(sf.urllib.request, "urlopen",
                               return_value=_Resp({"response": {"x": 1}})):
            self.assertEqual(sf.api_get_simple("M/v1", {"a": "b"}), {"x": 1})

    def test_sesion_web_ok_y_error(self):
        import tempfile
        import time
        jwt = _jwt()
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(sf, "ruta_token", lambda: pathlib.Path(d) / "t.bin"), \
                mock.patch.object(sf, "qr_iniciar", lambda: (URL, "1", "r")), \
                mock.patch.object(sf, "qr_esperar", lambda *a, **k: jwt):
            sf._QR.update(estado="inactivo", svg="", mensaje="")
            sf.qr_sesion_iniciar()
            for _ in range(100):
                if sf._QR["estado"] != "esperando":
                    break
                time.sleep(0.02)
            self.assertEqual(sf._QR["estado"], "ok")
            self.assertTrue((pathlib.Path(d) / "t.bin").exists())

            # sin «recordar»: queda en memoria y no se escribe nada
            (pathlib.Path(d) / "t.bin").unlink()
            sf._QR.update(estado="inactivo", svg="", mensaje="")
            sf.qr_sesion_iniciar(guardar=False)
            for _ in range(100):
                if sf._QR["estado"] != "esperando":
                    break
                time.sleep(0.02)
            self.assertEqual(sf._QR["estado"], "ok")
            self.assertFalse((pathlib.Path(d) / "t.bin").exists())
            self.assertEqual(sf._TOKEN_SESION["valor"], jwt)
            sf._TOKEN_SESION["valor"] = ""

        # dirección rara: se rechaza
        with mock.patch.object(sf, "qr_iniciar", lambda: ("http://malo/", "1", "r")):
            sf._QR.update(estado="inactivo", svg="", mensaje="")
            sf.qr_sesion_iniciar()
            for _ in range(100):
                if sf._QR["estado"] != "esperando":
                    break
                time.sleep(0.02)
            self.assertEqual(sf._QR["estado"], "error")
        sf._QR.update(estado="inactivo", svg="", mensaje="")

        # ya hay una en curso: no arranca otra
        sf._QR.update(estado="esperando", svg="", mensaje="")
        with mock.patch.object(sf.threading, "Thread") as hilo:
            sf.qr_sesion_iniciar()
            hilo.assert_not_called()
        sf._QR.update(estado="inactivo", svg="", mensaje="")

    def test_aviso_de_url_nueva_en_la_espera(self):
        vistas = []
        respuestas = iter([{"new_challenge_url": "https://s.team/q/1/2", "new_client_id": "9"},
                           {"access_token": "tok"}])
        with mock.patch.object(sf, "api_post", lambda s, c: next(respuestas)), \
                mock.patch.object(sf.time, "time", side_effect=[0, 0, 0, 100, 100, 100, 100]):
            self.assertEqual(sf.qr_esperar("1", "r", espera=500, intervalo=0,
                                           en_url=vistas.append), "tok")
        self.assertEqual(vistas, ["https://s.team/q/1/2"])


if __name__ == "__main__":
    unittest.main()
