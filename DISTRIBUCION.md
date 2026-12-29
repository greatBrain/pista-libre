# Distribución de Pista Libre — recomendaciones

Documento de trabajo (2026-12-28). Propone cómo hacer llegar Pista Libre a músicos que no son técnicos y qué
hay que cambiar antes. Las cifras son **medidas en esta máquina** o tienen su **fuente** al final; lo que aún
no se ha medido se marca como *pendiente de medir*.

---

## 1. Resumen

**Recomendación: un instalador estándar de Windows (`PistaLibre-Setup.exe`)**, como el de cualquier programa.
Descargar, doble clic, "Siguiente", y queda un icono en el menú Inicio y en el escritorio. Por dentro:

- La app "congelada" con **PyInstaller** (Python y todas las librerías dentro; el usuario no instala Python).
- Empaquetada con **Inno Setup** (instalador clásico con desinstalador).
- Se abre en **su propia ventana**, no en una pestaña del navegador con `localhost`.
- Lleva dentro **FFmpeg**, **Deno** (para YouTube) y el **modelo Rápido**: la primera canción se separa sin
  descargar nada.
- Instalador **firmado** para que Windows no lo muestre como peligroso.

macOS después, en una segunda fase (necesita un Mac y la cuenta de desarrollador de Apple). Linux, opcional.

---

## 2. La experiencia que buscamos

El usuario sabe descargar un archivo y hacer doble clic. No sabe qué es Python, un paquete, GitHub, el PATH ni
una terminal. Por tanto:

1. Entra en una página y pulsa **"Descargar para Windows"**.
2. Abre el archivo, acepta y pulsa **Siguiente** hasta terminar.
3. Abre **Pista Libre** desde el menú Inicio: se abre una ventana con la app, sin navegador ni direcciones.
4. Separa una canción **sin internet** (solo los enlaces de YouTube y otros sitios necesitan red).
5. Al cerrar la ventana, la app se cierra del todo; nada queda en segundo plano.
6. Si hay una versión nueva, la app lo avisa con un botón para descargarla.
7. Para quitarla: "Agregar o quitar programas", como cualquier otro.

---

## 3. Lo que impedía distribuirla (comprobado en el código) y su estado

Actualizado el 2026-12-29. ✅ resuelto en el código · 📦 se resuelve al empaquetar (no es un cambio del código) ·
⏳ pendiente.

| # | Situación | Por qué es un problema | Estado |
|---|---|---|---|
| 1 | La interfaz cargaba **Tailwind, Alpine.js, Howler y la fuente Inter desde CDN** | Sin internet la app salía sin estilos ni audio. Tailwind indica que su CDN es **solo para desarrollo** [1]: compila el CSS en el navegador en cada carga | ✅ CSS compilado (30 KB, `scripts/build_css.py`) y librerías y fuente en `frontend/assets/vendor`. Comparado píxel a píxel con la versión del CDN: idéntico. Un test impide volver a cargar nada de internet y otro avisa si el CSS no está al día |
| 2 | Guardaba proyectos y base de datos **dentro de la carpeta del programa** | En `C:\Archivos de programa` Windows no deja escribir | ✅ Fuera del código: carpeta de datos de la cuenta según el sistema (`%LOCALAPPDATA%\Pista Libre` en Windows; `platformdirs`). Un servidor la fija con `PISTA_DATA_DIR`. `scripts/move_data.py` traslada los datos de la ubicación antigua |
| 3 | Arrancaba en modo desarrollo: `0.0.0.0`, recarga y puerto 8000 fijos | Publicaba la app **a toda la red local**; el puerto podía estar ocupado | ✅ `127.0.0.1` por defecto; `PISTA_HOST` y `PISTA_PORT`; recarga solo en desarrollo (`PISTA_ENV`) |
| 4 | **CORS abierto** (`allow_origins=["*"]` con credenciales) | Cualquier web abierta en el navegador podía leer la API de la app local | ✅ Sin CORS: página y API comparten origen |
| 5 | Solo `POST /from-url` comprobaba el origen | Otra web podía **subir, separar, cancelar o borrar** proyectos (un formulario no necesita CORS) | ✅ La comprobación de origen cubre todas las escrituras de la API |
| 6 | Sin control de la cabecera Host | **DNS rebinding**: una web que apunta su dominio a 127.0.0.1 pasa por la propia app | ✅ `PISTA_ALLOWED_HOSTS` (por defecto `localhost,127.0.0.1`) |
| 7 | `/docs` y `/openapi.json` siempre activos | Publican el mapa completo de la API | ✅ Solo en desarrollo |
| 8 | **Sin logging configurado**: solo se veían los avisos; y los acentos salían rotos fuera de la consola | En producción no habría registro de separaciones, descargas ni errores | ✅ Registros de la app en la salida, en UTF-8, en los dos modos |
| 9 | Dependencias sin versión exacta y con las de pruebas mezcladas | Una instalación nueva podía recibir otra versión de FastAPI o torch y romperse | ✅ `requirements.lock` con las 54 versiones probadas; `requirements-dev.txt` para desarrollo |
| 10 | Necesita **FFmpeg** y **Node/Deno** en el PATH | El usuario no sabe instalarlos | 📦 El lanzador antepondrá su carpeta al PATH del proceso. No hace falta tocar el código: Demucs y yt-dlp los buscan allí |
| 11 | El modelo se **descarga en la primera separación** (Rápido: **167 MB**) | La primera vez parece colgada y sin internet no funciona | 📦 Incluirlo en el instalador (decisión 3 de la sección 10) |
| 12 | yt-dlp se actualiza con `pip install -U` | En una app instalada no hay `pip` | 📦 Sacar versiones de la app (sección 7) |
| 13 | Se abre escribiendo `http://localhost:8000` | Dirección técnica; si se cierra la pestaña, el usuario no sabe volver | 📦 Ventana propia en el lanzador |
| 14 | Al apagar con una separación en curso, el proceso **espera a que termine** (ya anotado en Hallazgos, sin verificar) | Cerrar la app podría dejarla minutos en segundo plano; un servidor la mataría a la fuerza | ⏳ Necesita su propio paso: distinguir "apagado" de "cancelada por el usuario" |

---

## 4. Opciones evaluadas

| Opción | Para el usuario | Para ti | Veredicto |
|---|---|---|---|
| **A. Instrucciones + `pip install`** (lo de hoy) | Imposible sin conocimientos técnicos | Nada que hacer | ❌ Descartada |
| **B. Docker** | Tiene que instalar Docker y usar comandos | Fácil de mantener | ❌ Descartada (mismo problema que A) |
| **C. App congelada (PyInstaller) + instalador (Inno Setup)** | Instalador clásico; funciona sin internet | Un *build* por plataforma; instalador grande | ✅ **Recomendada** |
| **D. Instalador pequeño que descarga Python y las librerías al instalar** | Descarga más corta, pero necesita internet al instalar y los errores de `pip` llegan al usuario | Más piezas que fallan en máquinas ajenas | ⚠️ Solo si el tamaño de C resultara inaceptable |
| **E. Servicio web (SaaS)**: la separación corre en un servidor | No instala nada | Otra arquitectura: servidores con GPU, costes por uso, cuentas, almacenamiento de audio ajeno y responsabilidad legal de los enlaces | ⏸️ Reevaluar si se valida el modelo de negocio |

Por qué **PyInstaller**: su modo de una carpeta (*one-folder*) es el predeterminado y el que su mantenedor
recomienda, porque no extrae nada en temporales al arrancar [4]. Es la herramienta con más experiencia
documentada empaquetando PyTorch, incluidos sus problemas de tamaño [4]. Si diera problemas con torch o con
Python 3.14, la alternativa a probar es **Briefcase** (BeeWare), que genera MSI y DMG.

Ventana propia: **pywebview** usa en Windows el motor **WebView2** (Edge/Chromium), el mismo de las pruebas.
WebView2 viene de serie en Windows 11 y se instaló por Windows Update en Windows 10 de casa desde 2022.
Microsoft recomienda incluir su instalador por si acaso: un *bootstrapper* de unos 2 MB [3].

---

## 5. Cómo sería el instalable (Windows)

### Qué lleva dentro

| Pieza | Tamaño | Fuente del dato |
|---|---|---|
| Librerías de Python (`site-packages` de hoy) | 686 MB, de ellos **torch 497 MB** | Medido (torch 2.15.0+cpu, Python 3.14.4) |
| Modelo Rápido (`hdemucs_mmi`) | 167 MB | Medido en la caché de Hugging Face (siguiendo sus enlaces simbólicos) |
| FFmpeg + FFprobe | 109 + 108 MB (versión "essentials" de gyan.dev instalada aquí) | Medido; una versión reducida, solo con lo que usa la app, debería pesar bastante menos (*pendiente de medir*) |
| Deno | *pendiente de medir* | No está instalado aquí |
| Python embebido, launcher y app | *pendiente de medir* | — |

**Instalado: lo medido suma ≈ 1,07 GB (686 + 167 + 217 MB), sin contar Deno ni el Python embebido.** El tamaño del instalador comprimido está pendiente de medir en el
primer *build*. Las pruebas (`pytest`, `httpx`) no se incluyen.

Los modelos Equilibrado (84 MB) y Máxima (4 × 81 MB = 321 MB), medidos, se siguen descargando solo si el
usuario los elige, como hoy.

### Cómo se comporta

- **Lanzador** (`Pista Libre.exe`): arranca el servidor en `127.0.0.1` (solo este equipo) y en un **puerto
  libre**, abre la ventana y apaga el servidor al cerrarla. Si ya está abierta, trae la ventana al frente en
  vez de abrir otra.
- **Datos del usuario** en `%LOCALAPPDATA%\Pista Libre\`: proyectos, base de datos y modelos descargados.
  La carpeta del programa queda de solo lectura, como debe ser.
- **Desinstalar** quita el programa y pregunta si borrar también los proyectos.
- **FFmpeg y Deno** se usan desde la carpeta del programa, sin tocar el PATH del sistema.

### Requisitos para el usuario

Windows 10 u 11 de 64 bits. RAM mínima: la app funciona en esta máquina con 7,8 GB; el mínimo real se fija
tras probar en equipos más modestos (*pendiente*). Disco: lo instalado más ≈ 6 MB por minuto de canción con el perfil
Rápido. Medido: las 4 pistas de "Solution" (4:38, MP3 a 192 kbps) ocupan 26,6 MB; con el original, 33 MB.

---

## 6. Confianza: firma del instalador

Un instalador **sin firmar** hace que Windows SmartScreen muestre "Windows protegió su PC". Un usuario no
técnico lo interpreta, con razón, como un virus.

- **Windows — Azure Artifact Signing** (antes *Trusted Signing*): plan Basic a **9,99 USD/mes**, con 5.000
  firmas incluidas. Admite particulares, que verifican su identidad con Microsoft Entra Verified ID [2].
  Conviene confirmar los requisitos vigentes antes de contratarlo.
- **macOS — Apple Developer Program: 99 USD/año.** Fuera de la App Store, la app tiene que estar firmada y
  **notarizada** o macOS no la abre. Desde macOS Sequoia ya no existe el atajo de Control+clic → Abrir [5].

Recomendación: **firmar desde la primera versión pública**. Sin firma, el primer contacto del usuario es un
aviso de peligro.

---

## 7. Actualizaciones

La descarga por enlace depende de yt-dlp, y YouTube y otros sitios cambian a menudo. Además, yt-dlp ya
necesita un intérprete de JavaScript para YouTube; Deno es el recomendado y el único activado por defecto [6].

- **Versión 1:** al abrirse, la app consulta un pequeño archivo público con la última versión. Si hay una
  nueva, muestra "Hay una versión nueva" con un botón que abre la página de descarga. Es simple y fiable.
- **Después:** actualización automática dentro de la app, si el ritmo de versiones lo justifica.
- Publicar una versión cuando yt-dlp corrija algo importante; si no, la descarga por enlace deja de funcionar
  para todos.

---

## 8. Licencias y aspectos legales

- Incluir un archivo de **licencias de terceros** con el instalador: Demucs (MIT), PyTorch (BSD), yt-dlp
  (Unlicense), Deno (MIT), fuente Inter (SIL OFL), FFmpeg y las demás librerías.
- **FFmpeg**: usar una versión **LGPL**. Una versión GPL obliga a distribuir la app entera bajo GPL.
- **Pesos de los modelos de Demucs**: comprobar su licencia antes de incluirlos en el instalador
  (*pendiente*).
- **Descarga por enlace**: la app ya avisa de usarla solo con contenido sobre el que se tienen derechos.
  Mantener ese aviso visible y en los términos de la página de descarga.

---

## 9. Plan por fases

**Fase 0 — Preparar la app (sin empaquetar todavía; la app sigue funcionando igual)**
- [x] Tailwind compilado a un CSS estático con su CLI *standalone* (un ejecutable, sin Node), y Alpine, Howler
  e Inter servidos desde `frontend/assets/vendor`. La app funciona sin internet.
- [x] Datos fuera del código: `%LOCALAPPDATA%\Pista Libre` (y su equivalente en macOS y Linux) sin que el lanzador
  tenga que indicarlo; `PISTA_DATA_DIR` para un servidor.
- [x] Entornos de desarrollo y producción, `127.0.0.1`, sin recarga en producción, logging.
- [x] Quitar el CORS abierto; origen comprobado en todas las escrituras; cabecera Host controlada.
- [x] Versiones exactas de las dependencias (`requirements.lock`).
- [ ] Lanzador: puerto libre, una sola instancia, ventana con pywebview, FFmpeg y Deno incluidos en el PATH.
- [ ] Apagado limpio con una separación en curso (fila 14).
- [ ] Número de versión visible en la app.

**Fase 1 — Primer *build* de Windows**
- [ ] PyInstaller en modo carpeta; medir el tamaño real y el tiempo de arranque.
- [ ] Probarlo en un Windows **limpio**, sin Python ni FFmpeg. **Windows Sandbox**, incluido en Windows 11
  Pro y Enterprise, sirve para esto sin otra máquina.

**Fase 2 — Instalador**
- [ ] Inno Setup: accesos directos, desinstalador, comprobación de WebView2 y pregunta al desinstalar.

**Fase 3 — Firma y publicación**
- [ ] Firma con Artifact Signing.
- [ ] Página de descarga sencilla: un botón, requisitos y capturas. El archivo puede alojarse en GitHub
  Releases; el usuario solo ve la página.
- [ ] Aviso de versión nueva.

**Fase 4 — macOS y Linux** (cuando Windows esté validado)
- [ ] macOS: *build* en un Mac, firma y notarización. Hay que medir el rendimiento de Demucs allí.
- [ ] Linux: AppImage, si hay demanda.

---

## 10. Decisiones que necesito de ti

1. **Plataformas:** ¿solo Windows en la primera versión? (recomendado)
2. **Ventana propia o navegador:** ¿ventana propia (recomendado) o abrir el navegador con un icono junto al
   reloj?
3. **Modelo incluido:** ¿incluir el modelo Rápido (+167 MB de descarga, funciona sin internet desde el
   primer uso; recomendado) o descargarlo en la primera separación?
4. **Enlaces de YouTube:** ¿incluirlos desde la v1 (Deno incluido y versiones más frecuentes) o lanzar solo
   con archivos y añadirlos después?
5. **Firma:** ¿contratas Artifact Signing (9,99 USD/mes) para la versión pública?
6. **Publicación:** ¿dónde vivirá la página de descarga?

---

## Fuentes

1. Tailwind CSS — Play CDN, "para desarrollo, no para producción": <https://tailwindcss.com/docs/installation/play-cdn>
2. Azure Artifact Signing — precios y SKU: <https://azure.microsoft.com/en-us/pricing/details/artifact-signing/> ·
   <https://learn.microsoft.com/en-us/azure/trusted-signing/how-to-change-sku> ·
   particulares: <https://techcommunity.microsoft.com/blog/microsoftsecurityandcompliance/-/4273554>
3. WebView2 — distribución y disponibilidad en Windows 10/11: <https://learn.microsoft.com/microsoft-edge/webview2/concepts/distribution>
4. PyInstaller — modos de empaquetado: <https://pyinstaller.org/en/stable/usage.html> ·
   tamaño con PyTorch: <https://discuss.pytorch.org/t/how-to-reduce-the-size-of-the-pytorch-package-after-using-pyinstaller-with-d-option-resulting-in-a-3gb-size-for-the-torch-file/194822>
5. Apple — Developer ID y notarización: <https://developer.apple.com/developer-id/> ·
   cuota y notarización sin coste extra: <https://developer.apple.com/forums/thread/746992> ·
   macOS Sequoia: <https://flaviocopes.com/apple-developer-free-vs-paid/>
6. yt-dlp — intérprete de JavaScript (Deno recomendado): <https://github.com/yt-dlp/yt-dlp/issues/15012> ·
   <https://github.com/yt-dlp/ejs>
