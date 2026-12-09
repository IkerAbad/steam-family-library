**Windows.** Descarga `steam-families.exe` y haz doble clic. Windows puede avisar de que no está firmado: **Más información -> Ejecutar de todas formas**. Los datos se guardan junto al ejecutable.

**Linux.**

```
chmod +x steam-families-linux
./steam-families-linux --datos datos
```

**macOS** (Apple Silicon).

```
chmod +x steam-families-macos
./steam-families-macos --datos datos
```

Si Gatekeeper lo bloquea: clic derecho -> Abrir, o `xattr -d com.apple.quarantine steam-families-macos`.

En los tres casos se abre una página en el navegador. En Windows, si Steam está cerrado, la app lee el token de su caché y pulsa **Actualizar** sola. Si Steam está abierto, pulsa **Cerrar Steam y leer el token**: la app lo cierra, lee el token, lo guarda y vuelve a abrir Steam. En Linux y macOS, pega el valor de la cookie `steamLoginSecure` en **Pegar el token a mano** y pulsa **Actualizar**.

**Windows sin Python.** `steam-families.zip` lleva el ejecutable, `iniciar.cmd`, el LEEME y la licencia. Descomprímelo y haz doble clic en `iniciar.cmd`. El código fuente está en la pestaña *Code* del repositorio.
