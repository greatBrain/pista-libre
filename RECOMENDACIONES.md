# Pista Libre — Recomendaciones: rendimiento, calidad, robustez y usabilidad

> Revisión del 9 de diciembre de 2026, sobre la rama `main`.
> Entorno revisado: `demucs 4.1.0`, `torch 2.15.0+cpu`, FFmpeg instalado, CPU de 8 núcleos y sin GPU.
> Este documento **complementa** a `mejoras.md`; no lo repite. Cuando un punto ya está allí, lo cito por su número (por ejemplo, *mejoras 2.1*).

**Cómo se verificó cada afirmación:**

- **[código]**: comprobado leyendo el código de este repo o el de `demucs` instalado en `.venv`.
- **[docs]**: sacado de la documentación oficial (PyPI de demucs 4.1.0, la docstring de `demucs/api.py` y el elemento GStreamer `demucs`).
- **[medir]**: hipótesis razonable que hay que medir en tu máquina antes de darla por buena.

---

## Resumen: las 8 cosas que más valen la pena

| # | Qué | Por qué | Esfuerzo |
|---|---|---|---|
| 1 | Separar en segundo plano, con progreso real y cancelación | Hoy la petición HTTP queda bloqueada minutos y el progreso es simulado | Medio |
| 2 | Corregir el anti-clipping por stem | Cambia el balance entre pistas: sumadas, ya no reproducen la canción original | Bajo |
| 3 | Recuperar sesiones al arrancar y escribir los stems de forma atómica | Un cierre a mitad de proceso deja basura y sesiones atascadas | Bajo |
| 4 | Precargar el modelo al iniciar el servidor | La primera separación paga la carga del modelo (y su descarga, si no está) | Bajo |
| 5 | Perfiles de calidad (Rápido / Equilibrado / Máxima) | Hoy se usa `hdemucs_mmi`, el modelo v3; `htdemucs` es el sucesor | Bajo-medio |
| 6 | Limitar por duración, no por MB | 10 MB son unos 60 s de WAV: el límite actual rechaza canciones normales | Bajo |
| 7 | Bucle A-B y velocidad sin cambiar el tono en la sala | Es lo que más se usa para estudiar un pasaje | Medio |
| 8 | Exportar el "menos uno" (la mezcla sin tu instrumento) en un solo archivo | Es el entregable que de verdad usa un músico | Bajo-medio |

---

## 1. Tiempos de procesamiento

### 1.1 Medir antes de optimizar

El log actual solo da el tiempo total. Sin el desglose por fase no sabemos qué optimizar.

- **Desglose por fase.** Registra por separado:
  - la decodificación (`_load_audio`),
  - la inferencia (`separate_tensor`),
  - la codificación MP3.
- **Una métrica estable.** Usa el **RTF** (*real-time factor*): segundos de proceso ÷ segundos de audio. La documentación de demucs da como referencia en CPU *"roughly 1.5 times the duration of the track"* **[docs]**, es decir, RTF ≈ 1.5.
- **Un benchmark repetible.** Un script `scripts/bench.py` que procese siempre el mismo clip de 60 s con cada combinación de modelo, `overlap` e hilos, y escriba una tabla. Así cada cambio de este documento se puede comparar con datos.

### 1.2 Precargar el modelo al arrancar

`_get_separator()` crea el `Separator` la primera vez que alguien separa **[código]**. Esa primera petición paga:

- cargar los pesos y aplicar `_optimize_loaded_model`;
- si los pesos no están en caché, **descargarlos** (el fallback desactiva `HF_HUB_OFFLINE` y descarga).

**Propuesta:**

- **Precarga en segundo plano.** Un `lifespan` de FastAPI que lance `AudioService._get_separator()` en un hilo al arrancar, sin bloquear el inicio del servidor.
- **Estado visible.** Exponer `model_ready: bool` en `/health`. Si alguien sube una canción antes de que el modelo esté listo, la interfaz puede decir "Preparando el motor…" en lugar de quedarse colgada.
- **Calentamiento.** Una inferencia de 1 s de silencio después de la carga hace que PyTorch reserve memoria y elija sus kernels antes del primer uso real **[medir]**.

### 1.3 GPU: hoy se ignora aunque exista

Hay dos motivos, y los dos se comprueban en el entorno actual **[código]**:

- **El `Separator` usa CPU por defecto.** En demucs 4.1.0 su firma es `device: str = 'cpu'`, y `_get_separator()` no pasa ningún `device`.
- **El PyTorch instalado no tiene GPU.** Es `torch 2.15.0+cpu`, una build sin CUDA.

**Propuesta:**

- **Elegir dispositivo.** Añadir `DEMUCS_DEVICE=auto|cpu|cuda` en la configuración. `auto` usa `cuda` si `torch.cuda.is_available()`, y si no, `cpu`.
- **Instalar la build correcta.** En una máquina con NVIDIA, instalar el wheel CUDA de PyTorch y documentarlo en el README.
- **Memoria de GPU.** La documentación pide al menos 3 GB de VRAM (unos 7 GB con los valores por defecto) y sugiere `--segment 8` si solo hay 3 GB **[docs]**.
- **No aplicar la optimización de CPU en GPU.** `_optimize_loaded_model` está pensada para OneDNN en CPU. En GPU no aporta y conviene saltarla **[medir]**.
- **Apple Silicon (`mps`).** No lo prometería sin probarlo; hay operaciones que caen a CPU.

### 1.4 Modelo y parámetros: el modelo actual es el v3

Configuración actual **[código]**:

| Parámetro | Valor | Nota |
|---|---|---|
| `DEMUCS_MODEL` | `hdemucs_mmi` | Hybrid Demucs **v3**, reentrenado con 800 canciones más |
| `segment` | 24 | Solo se aplica a `hdemucs_mmi` (el código pasa `None` a los demás modelos) |
| `shifts` | 0 | Sin pasadas extra |
| `overlap` | 0.02 | Muy bajo |
| `jobs` | 0 | Sin paralelismo extra |

Lo que dice la documentación **[docs]**:

- **`htdemucs`** es el modelo por defecto y el sucesor (Hybrid Transformer).
- **`htdemucs_ft`** es la versión afinada: *"4 times more time but might be a bit better"*. Por dentro son 4 modelos, uno por pista.
- **Los modelos Transformer aceptan `segment` como máximo de 7.8 s.** El código ya lo resuelve pasando `None`.
- **`--two-stems` no ahorra tiempo ni memoria**: separa todo y luego mezcla. Un modo karaoke (solo voz contra el resto) no necesita una ejecución distinta.
- **`shifts` multiplica el tiempo por N.** La documentación dice *"Don't use it unless you have a GPU"*.
- **`overlap`** vale 0.25 por defecto, y la documentación dice que *"can probably be reduced to 0.1"* para ganar algo de velocidad.

**Propuesta:** tres perfiles en lugar de un único `DEMUCS_MODEL`.

| Perfil | Modelo | overlap | shifts | Para qué |
|---|---|---|---|---|
| **Rápido** | `hdemucs_mmi` (el actual) | 0.02 | 0 | Sacar las pistas ya |
| **Equilibrado** (por defecto) | `htdemucs` | 0.1 | 0 | Mejor separación con un coste parecido **[medir]** |
| **Máxima calidad** | `htdemucs_ft` | 0.25 | 0 (1–2 con GPU) | Exportar o estudiar a fondo; unas 4 veces más lento |

- **Cada perfil en caché aparte.** El caché `_separator_cache` ya está indexado por nombre de modelo. Mantener cada perfil cargado en memoria cuesta RAM: con dos como máximo es razonable.
- **En la interfaz.** Basta un selector discreto de tres opciones junto a "Separar pistas", con el tiempo estimado de cada una (ver 4.6).

### 1.5 La deduplicación debe tener en cuenta el perfil

Hoy la reutilización depende solo del SHA-256 del archivo (`reuse_existing_session`) **[código]**. Si alguien separa una canción en "Rápido" y luego la pide en "Máxima calidad", recibiría los stems viejos.

**Propuesta:** la clave de reutilización debe ser `(sha256, modelo, overlap, shifts)`. Hay que guardar esos parámetros en la sesión (una columna nueva, con una migración v3 en `MIGRATIONS`).

### 1.6 Hilos de CPU

`demucs_torch_threads = max(1, min(6, cpu_count - 2))` da 6 en esta máquina **[código]**.

- **Medir 4, 6 y 8.** Con el benchmark de 1.1. Puede que el tope de 6 sea correcto o no; depende de si los núcleos son físicos o lógicos **[medir]**.
- **Fijar `torch.set_num_interop_threads(1)`.** Hay que hacerlo antes de la primera operación de PyTorch, porque después ya no se puede cambiar.

### 1.7 Hay que serializar las separaciones

Si dos separaciones corren a la vez, se reparten la CPU y las dos tardan más que si se hicieran en fila (*mejoras 2.2*). La cola de un solo worker de la sección 3.1 lo resuelve de paso.

---

## 2. Calidad de los stems

### 2.1 🔴 Bug: el anti-clipping cambia el balance entre pistas

`_encode_single_stem` llama a `prevent_clip(sources[stem], mode="rescale")` **para cada stem por separado** **[código]**. En demucs 4.1.0 eso hace `wav / max(1.01 * wav.abs().max(), 1)` **[código]**.

**Consecuencia:**

- Si la batería tiene un pico por encima de 1.0, solo la batería baja de volumen; las otras tres pistas no.
- Las pistas dejan de estar en la misma escala, y su suma ya no es la canción original.
- En una app cuyo uso central es mezclar las pistas, ese desbalance se nota.

**Arreglo (unas pocas líneas):** calcular **un único** factor de ganancia para las 4 pistas y aplicarlo a todas.

```python
peak = max(float(sources[s].abs().max()) for s in self.EXPECTED_STEMS)
gain = 1.0 / max(1.01 * peak, 1.0)
# en _encode_single_stem: wav_tensor = sources[stem_name] * gain   (sin prevent_clip)
```

### 2.2 MP3 a 192 kbps con el preset más rápido

Configuración actual: `demucs_mp3_bitrate=192` y `demucs_mp3_preset=7` (el más rápido) **[código]**.

- **El problema.** Los artefactos de la compresión MP3 se suman a los de la separación, y se notan más en pistas solas (una voz o un bajo aislados) que en la mezcla completa.
- **La propuesta.** Subir a 256 kbps con preset 2 (la mejor calidad). Las 4 pistas ya se codifican en paralelo y la codificación pesa poco al lado de la inferencia, así que el coste debería ser pequeño **[medir]**.
- **Formato sin pérdida.** Si alguien quiere WAV o FLAC para producir, tiene sentido solo en el perfil "Máxima calidad": guardar además FLAC de 24 bits.
  - FLAC ocupa unas 3 a 4 veces más que MP3 a 256 kbps, así que no lo haría para todos los perfiles.
  - La reproducción en la sala seguiría en MP3.

### 2.3 Revisar el overlap

Con `overlap=0.02`, el fundido entre segmentos dura unos 0.5 s. En pasajes densos pueden aparecer cambios audibles justo en las uniones.

**Propuesta:** escuchar un par de canciones en solo, con 0.02 y con 0.1, en los puntos de unión de los segmentos. Si la diferencia se oye, el perfil "Rápido" debería usar 0.1, como sugiere la documentación **[medir]**.

### 2.4 Modelo de 6 pistas para guitarristas y tecladistas

`htdemucs_6s` separa además **guitarra** y **piano**. La documentación advierte que el piano *"not working great"* **[docs]**.

- **Por qué vale la pena.** Hoy la pista "Otros" ya se presenta como "Guitarras, teclados, otros" **[código]**. Para un guitarrista, poder silenciar solo la guitarra es justo la funcionalidad que busca.
- **Cómo ofrecerlo.** Como opción ("Separar también guitarra y piano"), no por defecto.
- **Lo que cambia en la app:**
  - las pistas dejan de ser fijas: `EXPECTED_STEMS`, `STEM_NAMES` y `STEM_FILE_MAP` tendrían que admitir 6 (ya está apuntado en *mejoras 3.2*);
  - la sala de ensayo pasaría a mostrar 6 pistas.

### 2.5 Calidad del audio de entrada

Demucs separa mejor cuanto mejor es el audio de entrada. Para la descarga por enlace (sección 5):

- **Pedir el mejor audio disponible** (`bestaudio`) en lugar de un formato fijo.
- **Decodificar una sola vez y no recomprimir.** Pasar el audio descargado directo a PCM 44.1 kHz estéreo para Demucs, sin convertirlo antes a MP3.

---

## 3. Tolerancia a fallos y a errores del usuario

### 3.1 Trabajo en segundo plano con progreso real (amplía *mejoras 2.1*)

**Situación actual** **[código]**:

- `POST /separate` es una función síncrona que mantiene la petición HTTP abierta durante toda la separación.
- La barra de progreso del cliente es una animación (`creepProgress`), no el avance real.
- Si el usuario recarga la página, pierde el seguimiento aunque el proceso continúe.

**Diseño propuesto:**

1. **Una cola de un solo worker.** `ThreadPoolExecutor(max_workers=1)` a nivel de módulo, que además resuelve 1.7.
2. **`POST /separate` responde enseguida.** Devuelve `202` con el estado `queued`. Si la sesión ya está en cola o en proceso, devuelve el mismo trabajo en lugar de lanzar otro.
3. **Progreso real con el callback de demucs.** El `Separator` acepta `callback` y `callback_arg` **[código]**.
   - En cada segmento, el callback recibe `model_idx_in_bag`, `shift_idx`, `segment_offset`, `audio_length`, `models` y `state` (`"start"` o `"end"`).
   - Fórmula (con `shifts=0` se usa `max(shifts, 1)`):

   ```python
   frac = (d["model_idx_in_bag"] + (d["shift_idx"] + d["segment_offset"] / d["audio_length"]) / max(shifts, 1)) / d["models"]
   ```

   - Ese valor se guarda en un diccionario en memoria (`progress[session_id]`) y se expone en el `GET /api/sessions/{id}`, que ya existe.
   - El rango 0–90 % corresponde a la inferencia y el 90–100 % a la codificación.
4. **Cancelación.** La documentación de demucs dice *"To abort the separation, raise `KeyboardInterrupt`"* desde el callback **[código]**.
   - Un `POST /sessions/{id}/cancel` marca una bandera.
   - El callback la consulta y, si está activa, aborta.
   - La sesión vuelve a `pending`, o se borra.
5. **El cliente consulta el estado cada segundo.** Más adelante se puede pasar a Server-Sent Events, pero el sondeo es suficiente.
   - Guardar el `sessionId` en `localStorage` permite que, al recargar, la interfaz retome la barra de progreso.
6. **Aviso al salir.** Un `beforeunload` advierte solo si se está subiendo el archivo. Una vez en cola, cerrar la pestaña no pierde nada.

### 3.2 Recuperación al arrancar (resuelve *mejoras 6.2*)

Si el servidor se cae a mitad de una separación, la sesión queda en `processing` para siempre.

**Propuesta:** en el `lifespan`, marcar las sesiones que estaban en `processing` o `queued`:

- como `error`, con el mensaje "Se interrumpió; vuelve a intentarlo"; o
- volver a ponerlas en cola automáticamente.

### 3.3 Escritura atómica de los stems

Hoy los MP3 se escriben directamente en `stems/` **[código]**. Si el proceso se corta a mitad:

- quedan archivos incompletos;
- `has_complete_stems` podría darlos por buenos.

**Propuesta:**

- **Escribir aparte y renombrar.** Escribir en `stems.tmp/` y, solo cuando las 4 pistas estén completas, renombrar la carpeta a `stems/`. Renombrar dentro del mismo disco es una operación atómica.
- **Comprobar el tamaño.** `has_complete_stems` debería exigir además un tamaño mayor que 0.

### 3.4 Validar el audio antes de ponerlo en cola

Hoy se valida la extensión, los *magic bytes* y el tamaño **[código]**. Faltan comprobaciones baratas que evitan esperar minutos para acabar en un error:

- **Analizar el archivo al subirlo.** Una llamada a `ffprobe` con timeout de 10 s permite rechazar al momento:
  - archivos que no se pueden decodificar;
  - duración 0;
  - canciones más largas que el límite (ver 3.5);
  - archivos sin pista de audio.
- **Espacio en disco.** Comprobar con `shutil.disk_usage` antes de aceptar la subida.
- **FFmpeg disponible.** Indicarlo en `/health`. Demucs lo usa como respaldo cuando no puede leer el formato (*"FFmpeg is not installed."*) **[código]**, y la descarga por enlace lo va a necesitar sí o sí.

### 3.5 Limitar por duración, no por tamaño

Con el límite actual de 10 MB **[código]**:

- un WAV de 44.1 kHz y 16 bits ocupa unos 10 MB por minuto, así que cualquier WAV o FLAC de una canción completa queda rechazado;
- un MP3 a 320 kbps pasa solo hasta unos 4 minutos.

**Propuesta:**

- **Tamaño máximo de 150 MB**, solo como protección. Hay que leer el archivo en bloques para que el límite se aplique durante la subida (*mejoras 2.5*).
- **Duración máxima configurable de 15 min**, comprobada con `ffprobe`. La duración es lo que de verdad determina el tiempo de proceso.

### 3.6 Mensajes de error comprensibles (amplía *mejoras 1.4*)

Hoy el texto de la excepción llega tal cual a la interfaz (`"Falla durante la separación: ..."`) **[código]**.

**Propuesta:** traducir cada error técnico a un mensaje accionable y dejar el detalle técnico solo en el log.

| Causa técnica | Mensaje al usuario |
|---|---|
| `LoadAudioError` o fallo de ffprobe | "No pudimos leer este archivo. Prueba exportarlo como MP3 o WAV." |
| Falta de memoria (`RuntimeError` con "out of memory") | "La canción es demasiado larga para este equipo. Prueba el perfil Rápido o una canción más corta." |
| Pesos del modelo sin descargar y sin conexión | "Falta descargar el modelo de IA y no hay conexión a internet." |
| Disco lleno | "No queda espacio en disco. Borra proyectos antiguos." |
| Cancelado por el usuario | (sin error; vuelve al estado inicial) |

Además, añadir un **botón "Reintentar"** en el aviso de error, que vuelva a poner en cola la misma sesión sin pedir otra vez el archivo.

### 3.7 Otros problemas encontrados en el camino

- **Proyectos ocultos.** `list_ready_sessions(limit=10)` **[código]** deja fuera, en silencio, a partir del proyecto número 11.
  - Opciones: quitar el límite, o mostrar "Ver todos" con un buscador simple.
- **Audio original con extensión fija.** `serve_practice` construye `original_url` siempre como `original.mp3` **[código]**.
  - Si la canción se subió en WAV o FLAC, ese enlace de respaldo no existe.
  - Hoy no se nota porque solo se usa cuando falta algún stem, pero conviene corregirlo usando `_find_original_audio`.

---

## 4. Usabilidad y valor agregado (sin sobreinventar)

El criterio es simple: priorizar lo que hace un músico cuando practica con la app.

### 4.1 Bucle A-B — prioridad alta, esfuerzo bajo

Repetir un pasaje es *el* gesto de estudio.

- **Cómo se usa.** Dos marcas sobre la barra de tiempo, más la tecla `L` para activar o desactivar el bucle.
- **Implementación.** Con Howler basta un `seek(a)` en todas las pistas cuando la pista maestra pasa de `b`. Se apoya en el temporizador que ya existe.

### 4.2 Velocidad sin cambiar el tono — prioridad alta, esfuerzo medio

Practicar al 75 % es lo segundo que más se pide. Hay dos caminos:

- **En el navegador.** Usar elementos `<audio>` HTML5 con `playbackRate` y `preservesPitch = true`.
  - Riesgo: 4 elementos independientes se desincronizan con el tiempo. Hay que volver a alinearlos cada pocos segundos tomando la pista maestra como referencia.
  - Ojo: en el modo Web Audio de Howler, `rate()` **sí** cambia el tono.
- **En el servidor.** Generar con FFmpeg (`atempo`) versiones a 50, 75 y 90 % solo cuando se piden, y guardarlas en caché.
  - Es más simple de mantener en sincronía, pero cada velocidad tarda unos segundos la primera vez.

**Recomendación:** empezar por el servidor, con 3 velocidades fijas. Es robusto y no pelea con la sincronización actual.

### 4.3 Exportar el "menos uno" — prioridad alta, esfuerzo bajo-medio

Hoy se descargan las 4 pistas sueltas o un ZIP **[código]**. Lo que un músico quiere de verdad es **la canción sin su instrumento, en un solo archivo**, para llevarla al móvil o a un ensayo.

- **Endpoint.** `GET /download/mix?session=…&mute=bass`.
- **Implementación.** FFmpeg con `amix`, o bien `torchaudio`, sumando las pistas activas con los volúmenes que el usuario dejó en la mezcla.
- **En la interfaz.** Un botón "Descargar mi mezcla" junto a "Descargar stems".

### 4.4 Recordar la mezcla de cada proyecto — prioridad media, esfuerzo bajo

Guardar en `localStorage` el estado de cada pista por proyecto: volúmenes, silenciadas, solo y el bucle. Al volver a abrir el proyecto, la sala queda exactamente como se dejó.

### 4.5 Atajos de teclado — prioridad media, esfuerzo bajo

Ya existe Espacio para reproducir y pausar **[código]**. Propuesta:

- **`1`–`4`**: silenciar la pista correspondiente; **`Mayús + 1`–`4`**: escucharla sola.
- **`←` / `→`**: retroceder o avanzar 5 s.
- **`L`**: bucle; **`[` y `]`**: fijar los puntos A y B.
- **`?`**: mostrar una chuleta con todos los atajos.

Con el instrumento en las manos, el teclado es más cómodo que el ratón.

### 4.6 Tiempo estimado y aviso al terminar — prioridad media, esfuerzo bajo

- **Antes de separar.** Mostrar "Tardará unos 3 min" (RTF medido × duración del audio). El RTF se calcula con la media de las últimas separaciones en esa máquina, así que se ajusta solo.
- **Al terminar.** Enviar una notificación del sistema (Notification API, pidiendo permiso la primera vez). El usuario suele irse a otra pestaña mientras espera; el porcentaje en el título de la pestaña ya existe y se mantiene.

### 4.7 Renombrar proyectos — prioridad baja, esfuerzo bajo

Hoy el nombre sale de `original_filename` **[código]**, así que un archivo `track01_final_v2.mp3` queda como "Track01 Final V2" para siempre.

**Propuesta:** un título editable guardado en la base de datos. Con la descarga por enlace, el título se rellenaría solo con el del vídeo.

### 4.8 Transportar el tono — prioridad baja, esfuerzo medio

Útil para cantantes (subir o bajar ±2 semitonos). Se generaría en el servidor con FFmpeg (`rubberband`, si la build lo incluye, o `asetrate` combinado con `atempo`). Lo dejaría para después de 4.2, porque comparte la misma infraestructura.

### Lo que **no** recomiendo (sería sobreinventar)

- Cuentas de usuario, la nube o compartir proyectos: es una app local y personal.
- Detección de acordes o tonalidad, metrónomo o grabación: son productos en sí mismos.
- "Mejorar con IA" o masterizar los stems: aporta poco y puede degradar el resultado.

---

## 5. Descarga por enlace (lo que falta para la pestaña "Desde enlace")

FFmpeg **no descarga** de YouTube ni de SoundCloud. La herramienta estándar es **yt-dlp**, que a su vez usa FFmpeg para extraer el audio.

**Diseño que encaja con la sección 3.1:**

1. **Endpoint.** `POST /api/sessions/from-url` con `{ url }`. Crea la sesión en el estado `downloading` y la pone en la misma cola.
2. **Descarga** con la API de Python de yt-dlp. Opciones:

   ```python
   {
       "format": "bestaudio/best",
       "noplaylist": True,
       "match_filter": "!is_live & duration < 900",
       "max_filesize": 150 * 1024 * 1024,
   }
   ```

3. **Progreso.** Los `progress_hooks` de yt-dlp alimentan el mismo diccionario `progress[session_id]`. Por ejemplo: 0–20 % para la descarga y 20–100 % para la separación.
4. **Después de descargar**, el pipeline es el mismo que al subir un archivo: validación con `ffprobe`, deduplicación por hash y separación.
5. **Título del proyecto.** Se toma de los metadatos (`info["title"]`).
6. **Errores que hay que traducir:** enlace no válido, vídeo privado o con restricción de edad, transmisión en vivo, demasiado largo y sin conexión.
7. **Spotify queda fuera.** Su audio está protegido con DRM y no se puede descargar. La interfaz ya no lo menciona.
8. **Nota legal.** Un aviso corto en la interfaz: "Usa solo contenido que tengas derecho a descargar."

**Dependencia:** añadir `yt-dlp` en `requirements.txt` y actualizarlo con frecuencia, porque los sitios cambian a menudo y eso rompe versiones viejas.

---

## 6. Sobre GStreamer (`gst-plugin-demucs`)

Lo revisé porque estaba en los enlaces. **No lo recomiendo para Pista Libre**:

- Es un elemento de *streaming* en tiempo real: trozos de 3 s, `processing-latency` y salidas por pista (`src_vocals`, etc.) **[docs]**.
- Por dentro sigue usando el módulo de Python `demucs`, ya sea en local, embebido con pyo3 o a través de un servicio WebSocket **[docs]**.
- Para separar un archivo completo no aporta velocidad ni calidad, y añade una dependencia pesada (GStreamer más un plugin en Rust).
- Solo tendría sentido si algún día se quiere separar en vivo, por ejemplo desde una entrada de audio.

Nota aparte: `demucs.danielfrg.com` tampoco es una versión modificada de la librería. Es la documentación de un servicio web en Google Cloud Run que ejecuta Demucs, y no aporta opciones nuevas.

---

## 7. Orden de trabajo sugerido

| Fase | Contenido | Resultado |
|---|---|---|
| **1. Robustez** | 2.1 (ganancia común), 3.3, 3.2, 1.2, 3.1 (cola + progreso real + cancelación), 3.6 | Nada se cuelga, el progreso es real y no se pierde trabajo |
| **2. Entrada** | 3.4, 3.5, 3.7 y la sección 5 (descarga por enlace) | Se aceptan canciones reales desde archivo o enlace |
| **3. Calidad** | 1.1 (benchmark), 1.4 (perfiles), 1.5, 2.2, 1.3 (GPU) | Mejores stems, con una medición que lo respalda |
| **4. Sala de ensayo** | 4.1, 4.3, 4.4, 4.5, 4.2, 4.6 | Más útil para practicar |
| **Opcional** | 2.4 (6 pistas), 4.7, 4.8 | Más valor para perfiles concretos de músico |

**Importante:** el benchmark de la fase 3 conviene hacerlo **antes** de cambiar el modelo por defecto. Las cifras de velocidad de este documento salen de la documentación, no de mediciones en tu equipo.
