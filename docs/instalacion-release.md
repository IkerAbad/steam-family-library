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

En los tres casos se abre una página en el navegador. Pulsa **Iniciar sesión con QR**, escanéalo con la app móvil de Steam (Steam Guard) y la app se actualiza sola. En Windows, si Steam está cerrado, la app usa la sesión del cliente y no hace falta el QR.

**Windows sin Python.** `steam-families.zip` lleva el ejecutable, `iniciar.cmd`, el LEEME y la licencia. Descomprímelo y haz doble clic en `iniciar.cmd`. El código fuente está en la pestaña *Code* del repositorio.
