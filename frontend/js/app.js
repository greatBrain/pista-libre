/**
 * Pista Libre — Controlador de Sala de Ensayo Multitrack (Howler.js + Alpine.js)
 *
 * Responsabilidad:
 * - Orquestar la carga y reproducción sincronizada de las 4 pistas (vocals, drums, bass, other)
 *   sobre el grafo Web Audio API gestionado por Howler.js.
 * - Aplicar en tiempo real los estados de mezcla (Mute, Solo, Ganancia por canal y Volumen Máster).
 * - Exponer un estado reactivo limpio para Alpine.js y degradar con elegancia a modo visual
 *   cuando una sala de ensayo no tenga archivos físicos en disco.
 * - Dibujar la forma de onda real de cada pista (picos calculados en el servidor) en <canvas>.
 */

const STEM_KEYS = ["vocals", "drums", "bass", "other"];
const MAX_DRIFT_SECONDS = 0.035; // 35ms umbral máximo de desfase permitido entre pistas

// Barras de la forma de onda, en px CSS: ancho de cada barra y hueco entre barras
const WAVE_BAR_GAP = 1;
const WAVE_SLOT = 3;

/**
 * Dibuja los picos (0..1) como barras simétricas respecto al centro, en el color de texto del lienzo.
 * Escala con maxPeak (el mayor de las 4 pistas): una pista que suena poco se ve pequeña frente a las demás.
 * Agrupa los picos según el ancho disponible, así que sirve igual para un móvil que para un monitor ancho.
 */
function drawWaveform(canvas, peaks, maxPeak) {
    const width = canvas.clientWidth;
    const height = canvas.clientHeight;
    if (!width || !height || !peaks.length) return;

    const dpr = window.devicePixelRatio || 1;
    canvas.width = Math.round(width * dpr);
    canvas.height = Math.round(height * dpr);
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);
    ctx.fillStyle = getComputedStyle(canvas).color;

    const bars = Math.max(1, Math.floor(width / WAVE_SLOT));
    const slot = width / bars; // reparte el sobrante: la última barra acaba en el borde, como el tiempo
    const mid = height / 2;
    for (let i = 0; i < bars; i++) {
        const from = Math.floor((i * peaks.length) / bars);
        const to = Math.max(from + 1, Math.floor(((i + 1) * peaks.length) / bars));
        let peak = 0;
        for (let j = from; j < to && j < peaks.length; j++) {
            if (peaks[j] > peak) peak = peaks[j];
        }
        const half = Math.max(0.5, (peak / maxPeak) * (mid - 1)); // el silencio se ve como una línea
        ctx.fillRect(i * slot, mid - half, slot - WAVE_BAR_GAP, half * 2);
    }
}

// m:ss, como la duración del panel "Mis proyectos" y las marcas de la regla (4:26, no 04:26)
function formatSecondsToMMSS(totalSeconds) {
    const safeSecs = Math.max(0, Math.floor(totalSeconds || 0));
    const mins = Math.floor(safeSecs / 60);
    const secs = safeSecs % 60;
    return `${mins}:${String(secs).padStart(2, "0")}`;
}

// Separación en curso guardada en el navegador: el Inicio la retoma y muestra su progreso al cargarse
const PENDING_SEPARATION_KEY = "pistaLibre.pendingSeparation";

// Tiempo estimado de separar una canción con un perfil ({rtf, cached} del servidor). Sin duración no hay
// estimación. Si el modelo aún no está en disco, la primera vez se suma su descarga, que no se puede estimar
function formatEstimate(durationSeconds, profile) {
    if (!durationSeconds) return profile.cached ? "" : "requiere descarga";
    const minutes = Math.round((durationSeconds * profile.rtf) / 60);
    const time = minutes < 1 ? "menos de 1 min" : `≈ ${minutes} min`;
    return profile.cached ? time : `${time} + descarga`;
}

// Descarga por enlace (paso 12): comprobación inmediata, sin red, de lo que se ha pegado. Reconoce el sitio y
// avisa de lo que seguro no va a funcionar (DRM, listas, otro esquema). Las mismas reglas que check_link en el
// servidor, que tiene la última palabra. Devuelve { valid, tone: ''|'ok'|'error', text, url, host }.
const LINK_SITES = [
    [/(^|\.)youtube\.com$|^youtu\.be$/, "YouTube"],
    [/(^|\.)soundcloud\.com$/, "SoundCloud"],
    [/(^|\.)bandcamp\.com$/, "Bandcamp"],
    [/(^|\.)vimeo\.com$/, "Vimeo"],
];
const LINK_AUDIO_FILE = /\.(mp3|wav|flac|m4a|aac|ogg|oga|opus|webm)$/i;
const LINK_MAX_LENGTH = 2048;

// Nombre del proyecto sin su extensión de audio. Solo esas: el nombre provisional de un enlace es el sitio
// ("youtube.com"), y un título puede llevar puntos ("Mr. Brightside")
function projectName(filename) {
    return (filename || "").replace(/\.(mp3|wav|flac|m4a|aac|ogg|oga|opus|webm|mp4)$/i, "");
}

function describeLink(text) {
    let raw = (text || "").trim();
    if (!raw) return { valid: false, tone: "", text: "" };
    const invalid = (message) => ({ valid: false, tone: "error", text: message });
    // Copiado sin el esquema ("youtube.com/watch?v=…"): se completa en vez de rechazarlo
    if (/^[\w-]+(\.[\w-]+)+(:\d+)?\//.test(raw)) raw = "https://" + raw;
    if (raw.length > LINK_MAX_LENGTH || /\s/.test(raw)) return invalid("Esto no parece un enlace. Copia la dirección completa de la canción.");
    let url;
    try {
        url = new URL(raw);
    } catch (_) {
        return invalid("Esto no parece un enlace. Copia la dirección completa de la canción.");
    }
    if (url.protocol !== "http:" && url.protocol !== "https:") return invalid("El enlace debe empezar por https://");
    if (url.username || url.password) return invalid("El enlace no puede llevar usuario ni contraseña.");

    const host = url.hostname.toLowerCase();
    const bare = host.replace(/^(www|m|music)\./, "");
    const drm = (service) => invalid(`${service} protege su música con DRM y no se puede descargar. Busca la canción en YouTube o SoundCloud.`);
    if (/(^|\.)spotify\.com$/.test(host) && /^\/(intl-[a-z-]+\/)?(track|album|playlist|artist)\//i.test(url.pathname)) return drm("Spotify");
    if (host === "music.apple.com") return drm("Apple Music");

    const site = (LINK_SITES.find(([pattern]) => pattern.test(bare)) || [])[1];
    if (site === "YouTube" && url.pathname === "/playlist") {
        return invalid("Es una lista de reproducción. Abre una sola canción y copia su enlace.");
    }
    let note;
    if (site === "YouTube" && url.searchParams.has("list") && url.searchParams.has("v")) {
        note = "YouTube · se descargará solo esta canción, no la lista";
    } else if (site) {
        note = `Enlace de ${site}`;
    } else if (LINK_AUDIO_FILE.test(url.pathname)) {
        note = `Archivo de audio en ${bare}`;
    } else {
        note = `Enlace de ${bare} · se comprobará al descargar`;
    }
    return { valid: true, tone: "ok", text: note, url: url.href, host: bare };
}

// Intervalos posibles entre marcas de la regla (s): se usa el menor que deje al menos RULER_MIN_GAP px
const RULER_STEPS = [5, 10, 15, 30, 60, 120, 300, 600];
const RULER_MIN_GAP = 72;
// Teclas de la regla de tiempo: segundos que avanza (o retrocede) cada una
const RULER_KEY_SECONDS = { ArrowRight: 5, ArrowUp: 5, ArrowLeft: -5, ArrowDown: -5, PageUp: 30, PageDown: -30 };
// Bucle A-B: duración mínima del pasaje y margen (s) antes de B en el que se programa el salto exacto. El
// temporizador de la sala solo mira cada 100 ms; un salto decidido ahí llegaría hasta 100 ms tarde
const LOOP_MIN_SECONDS = 1;
const LOOP_LOOKAHEAD_SECONDS = 0.25;

window.practiceRoom = function () {
    let songConfig = {};
    const dataEl = document.getElementById("song-config-data");
    if (dataEl && dataEl.textContent) {
        try {
            songConfig = JSON.parse(dataEl.textContent);
        } catch (e) {
            songConfig = {};
        }
    }

    // El servidor manda la duración en segundos; sin dato (sesiones antiguas), una provisional hasta cargar el audio
    const initialDuration = songConfig.duration_seconds || 225;
    const realStemsMap = songConfig.real_stems || {};
    const stemsUrls = songConfig.stems || {};
    const hasAnyRealFile = STEM_KEYS.some((key) => Boolean(realStemsMap[key] && stemsUrls[key]));
    // Fuera del estado de Alpine a propósito: son miles de números que no necesitan reactividad
    let wavePeaks = null;
    let wavePeakMax = 1;
    // Bucle A-B, también fuera del estado: última posición vista (para saber si se acaba de cruzar B) y salto programado
    let loopLastPos = 0;
    let loopTimer = null;

    return {
        isPlaying: false,
        isLoading: hasAnyRealFile,
        hasRealAudio: hasAnyRealFile,
        loadedCount: 0,
        expectedCount: 0,
        timer: null,
        howls: {},
        masterKey: null,
        currentTimeSeconds: 0,
        totalDurationSeconds: initialDuration,
        playbackProgress: 0,
        masterVolume: 85,
        wavesReady: false,
        // Bucle A-B en segundos (null: sin marcar). Las 4 pistas duran lo mismo y empiezan a la vez, así que
        // basta con llevarlas juntas a A al llegar a B
        loopA: null,
        loopB: null,
        loopOn: false,
        waveformBox: null, // { left, width } del waveform en px, relativo a x-ref="tracksArea"
        tracks: {
            vocals: { muted: false, solo: false, volume: 80 },
            drums: { muted: false, solo: false, volume: 75 },
            bass: { muted: false, solo: false, volume: 70 },
            other: { muted: false, solo: false, volume: 65 },
        },

        init() {
            if (this.hasRealAudio && typeof Howl !== "undefined") {
                this.initHowlerEngine();
            } else {
                this.hasRealAudio = false;
                this.isLoading = false;
            }

            // Atajo de barra espaciadora para Play/Pause rápido con instrumento en mano
            this._keyHandler = (e) => {
                if (e.code !== "Space") return;
                const tag = (e.target && e.target.tagName) ? e.target.tagName.toLowerCase() : "";
                if (tag === "input" || tag === "button" || tag === "textarea" || tag === "a") return;
                e.preventDefault();
                this.togglePlay();
            };
            window.addEventListener("keydown", this._keyHandler);

            // Liberar recursos de audio al salir de la sala
            this._unloadHandler = () => this.cleanupAudio();
            window.addEventListener("pagehide", this._unloadHandler);

            this.loadWaveforms();

            // El cabezal sigue al waveform real aunque cambie el ancho disponible
            // (panel lateral, ventana redimensionada o cambio de breakpoint)
            this.$nextTick(() => this.measureWaveform());
            if (typeof ResizeObserver !== "undefined" && this.$refs.tracksArea) {
                this._resizeObserver = new ResizeObserver(() => {
                    this.measureWaveform();
                    this.drawWaveforms();
                });
                this._resizeObserver.observe(this.$refs.tracksArea);
            }
        },

        measureWaveform() {
            const area = this.$refs.tracksArea;
            const wave = area ? area.querySelector("[data-waveform]") : null;
            if (!area || !wave) {
                this.waveformBox = null;
                return;
            }
            const areaRect = area.getBoundingClientRect();
            const waveRect = wave.getBoundingClientRect();
            this.waveformBox = waveRect.width > 0
                ? { left: waveRect.left - areaRect.left, width: waveRect.width }
                : null;
        },

        async loadWaveforms() {
            // Solo con las 4 pistas reales; si no, el carril se queda con su línea central
            if (!songConfig.id || !songConfig.stems_ready) return;
            try {
                const res = await fetch(`/api/sessions/${encodeURIComponent(songConfig.id)}/waveform`);
                if (!res.ok) return;
                const data = await res.json();
                if (!data || !data.peaks) return;
                wavePeaks = data.peaks;
                const all = Object.values(wavePeaks).flat();
                wavePeakMax = Math.max(0.001, ...all);
            } catch (e) {
                return; // sin red o respuesta inválida: la sala funciona igual, sin dibujo
            }
            this.wavesReady = true;
            this.$nextTick(() => this.drawWaveforms());
        },

        drawWaveforms() {
            const area = this.$refs.tracksArea;
            if (!wavePeaks || !area) return;
            area.querySelectorAll("[data-waveform]").forEach((lane) => {
                const peaks = wavePeaks[lane.dataset.stem];
                if (!peaks) return;
                lane.querySelectorAll("canvas").forEach((canvas) => drawWaveform(canvas, peaks, wavePeakMax));
            });
        },

        /**
         * Marcas de la regla: principales con etiqueta (m:ss) y una intermedia sin etiqueta entre cada par.
         * La etiqueta se omite cerca del final para que no se salga por la derecha.
         */
        get rulerTicks() {
            const duration = this.totalDurationSeconds;
            const width = this.waveformBox ? this.waveformBox.width : 0;
            if (!duration || !width) return [];
            const major = RULER_STEPS.find((s) => (s / duration) * width >= RULER_MIN_GAP) || RULER_STEPS[RULER_STEPS.length - 1];
            const ticks = [];
            for (let i = 0; (i * major) / 2 <= duration; i++) {
                const t = (i * major) / 2;
                const pct = (t / duration) * 100;
                const isMajor = i % 2 === 0;
                ticks.push({ t, pct, label: isMajor ? (pct < 96 ? formatSecondsToMMSS(t) : "") : null });
            }
            return ticks;
        },

        // Pulsar o arrastrar sobre la regla; un fotograma por movimiento como mucho (cada salto mueve 4 pistas)
        startRulerSeek(event) {
            if (event.button !== undefined && event.button !== 0) return;
            const ruler = event.currentTarget;
            let pendingX = null;
            const seekAt = (clientX) => {
                const rect = ruler.getBoundingClientRect();
                if (!rect.width) return;
                this.seekTo((Math.max(0, Math.min(rect.width, clientX - rect.left)) / rect.width) * 100);
            };
            const onMove = (e) => {
                if (pendingX === null) requestAnimationFrame(() => { seekAt(pendingX); pendingX = null; });
                pendingX = e.clientX;
            };
            const onEnd = () => {
                ruler.removeEventListener("pointermove", onMove);
                ruler.removeEventListener("pointerup", onEnd);
                ruler.removeEventListener("pointercancel", onEnd);
            };
            ruler.setPointerCapture(event.pointerId);
            ruler.addEventListener("pointermove", onMove);
            ruler.addEventListener("pointerup", onEnd);
            ruler.addEventListener("pointercancel", onEnd);
            seekAt(event.clientX);
        },

        onRulerKey(event) {
            const duration = this.totalDurationSeconds;
            if (!duration) return;
            let target;
            if (event.key in RULER_KEY_SECONDS) target = this.currentTimeSeconds + RULER_KEY_SECONDS[event.key];
            else if (event.key === "Home") target = 0;
            else if (event.key === "End") target = duration;
            else return;
            event.preventDefault();
            this.seekTo((Math.max(0, Math.min(duration, target)) / duration) * 100);
        },

        get playheadStyle() {
            if (!this.waveformBox) return "display: none";
            const { left, width } = this.waveformBox;
            return `left: ${left + (this.playbackProgress / 100) * width}px`;
        },

        initHowlerEngine() {
            const activeKeys = STEM_KEYS.filter((k) => Boolean(realStemsMap[k] && stemsUrls[k]));
            this.expectedCount = activeKeys.length;
            this.masterKey = activeKeys[0] || null;

            Howler.volume(this.masterVolume / 100);

            activeKeys.forEach((key) => {
                const howl = new Howl({
                    src: [stemsUrls[key]],
                    preload: true,
                    onload: () => {
                        this.loadedCount += 1;
                        const dur = howl.duration();
                        if (dur && dur > 0) {
                            this.totalDurationSeconds = Math.round(dur);
                        }
                        if (this.loadedCount >= this.expectedCount) {
                            this.isLoading = false;
                            this.applyMixState();
                        }
                    },
                    onloaderror: () => {
                        this.loadedCount += 1;
                        if (this.loadedCount >= this.expectedCount) {
                            this.isLoading = false;
                        }
                    },
                    onend: () => {
                        // Con B al final de la canción, el salto llega aquí: las pistas ya se han detenido
                        if (key === this.masterKey && !this.followLoop(this.totalDurationSeconds)) {
                            this.isPlaying = false;
                            this.stopTimer();
                            this.currentTimeSeconds = this.totalDurationSeconds;
                            this.playbackProgress = 100;
                        }
                    },
                });
                this.howls[key] = howl;
            });
        },

        hasAnySolo() {
            return Object.values(this.tracks).some((t) => t.solo);
        },

        isTrackDimmed(key) {
            const track = this.tracks[key];
            if (!track) return false;
            if (track.muted) return true;
            if (this.hasAnySolo() && !track.solo) return true;
            return false;
        },

        applyMixState() {
            if (!this.hasRealAudio || typeof Howler === "undefined") return;

            Howler.volume(this.masterVolume / 100);
            const anySolo = this.hasAnySolo();

            STEM_KEYS.forEach((key) => {
                const track = this.tracks[key];
                const howl = this.howls[key];
                if (!track || !howl) return;

                const isAudible = !track.muted && (!anySolo || track.solo);
                howl.mute(!isAudible);
                howl.volume(track.volume / 100);
            });
        },

        updateTrackVolume(key) {
            if (!this.tracks[key]) return;
            this.applyMixState();
        },

        toggleMute(key) {
            this.tracks[key].muted = !this.tracks[key].muted;
            if (this.tracks[key].muted) {
                this.tracks[key].solo = false;
            }
            this.applyMixState();
        },

        toggleSolo(key) {
            this.tracks[key].solo = !this.tracks[key].solo;
            if (this.tracks[key].solo) {
                this.tracks[key].muted = false;
            }
            this.applyMixState();
        },

        togglePlay() {
            if (this.isLoading) return;

            if (this.currentTimeSeconds >= this.totalDurationSeconds) {
                this.seekTo(0);
            }

            this.isPlaying = !this.isPlaying;

            if (this.hasRealAudio) {
                if (this.isPlaying) {
                    this.applyMixState();
                    const targetTime = this.currentTimeSeconds;
                    STEM_KEYS.forEach((key) => {
                        const howl = this.howls[key];
                        if (howl) {
                            howl.seek(targetTime);
                            if (!howl.playing()) {
                                howl.play();
                            }
                        }
                    });
                    this.startTimer();
                } else {
                    STEM_KEYS.forEach((key) => {
                        if (this.howls[key]) {
                            this.howls[key].pause();
                        }
                    });
                    this.stopTimer();
                }
            } else {
                if (this.isPlaying) {
                    this.startTimer();
                } else {
                    this.stopTimer();
                }
            }
        },

        restart() {
            this.seekTo(0);
        },

        seekTo(progressVal) {
            const clampedProgress = Math.max(0, Math.min(100, parseFloat(progressVal) || 0));
            this.playbackProgress = clampedProgress;
            this.currentTimeSeconds = (clampedProgress / 100) * this.totalDurationSeconds;
            clearTimeout(loopTimer);
            loopTimer = null;
            loopLastPos = this.currentTimeSeconds;

            if (this.hasRealAudio) {
                STEM_KEYS.forEach((key) => {
                    if (this.howls[key]) {
                        this.howls[key].seek(this.currentTimeSeconds);
                    }
                });
            }
        },

        seekFromWaveform(event) {
            const container = event.currentTarget;
            if (!container) return;
            const rect = container.getBoundingClientRect();
            if (!rect.width) return;
            const clickX = Math.max(0, Math.min(rect.width, event.clientX - rect.left));
            const percentage = (clickX / rect.width) * 100;
            this.seekTo(percentage);
        },

        startTimer() {
            this.stopTimer();

            if (this.hasRealAudio) {
                this.timer = setInterval(() => {
                    const master = this.howls[this.masterKey];
                    if (!master || !this.isPlaying) return;

                    const pos = master.seek();
                    if (typeof pos === "number") {
                        if (this.followLoop(pos)) return;
                        this.currentTimeSeconds = pos;
                        this.playbackProgress = this.totalDurationSeconds > 0
                            ? Math.min(100, (pos / this.totalDurationSeconds) * 100)
                            : 0;

                        // Corrección automática de deriva (drift) entre pistas
                        STEM_KEYS.forEach((key) => {
                            if (key === this.masterKey) return;
                            const secondary = this.howls[key];
                            if (!secondary || !secondary.playing()) return;
                            const secPos = secondary.seek();
                            if (typeof secPos === "number" && Math.abs(secPos - pos) > MAX_DRIFT_SECONDS) {
                                secondary.seek(pos);
                            }
                        });
                    }
                }, 100);
            } else {
                this.timer = setInterval(() => {
                    if (this.currentTimeSeconds < this.totalDurationSeconds) {
                        if (this.followLoop(this.currentTimeSeconds + 1)) return;
                        this.currentTimeSeconds += 1;
                        this.playbackProgress = Math.min(
                            100,
                            (this.currentTimeSeconds / this.totalDurationSeconds) * 100
                        );
                    } else {
                        this.isPlaying = false;
                        this.stopTimer();
                    }
                }, 1000);
            }
        },

        stopTimer() {
            clearTimeout(loopTimer);
            loopTimer = null;
            if (this.timer) {
                clearInterval(this.timer);
                this.timer = null;
            }
        },

        cleanupAudio() {
            this.stopTimer();
            if (this._resizeObserver) {
                this._resizeObserver.disconnect();
                this._resizeObserver = null;
            }
            STEM_KEYS.forEach((key) => {
                if (this.howls[key]) {
                    this.howls[key].stop();
                    this.howls[key].unload();
                }
            });
        },

        /**
         * Marca A o B en la posición exacta (Howler la calcula con el reloj de audio; currentTimeSeconds va cada
         * 100 ms). Si B queda antes que A, se intercambian; el pasaje mide al menos LOOP_MIN_SECONDS. Marcar B
         * activa el bucle y vuelve a A, como el A-B de un reproductor.
         */
        markLoopPoint(point) {
            if (point === "B" && this.loopA === null) return;
            const duration = this.totalDurationSeconds;
            const master = this.isPlaying && this.howls[this.masterKey];
            const t = Math.min(duration, master ? master.seek() : this.currentTimeSeconds);
            let [a, b] = point === "A" ? [t, this.loopB] : [this.loopA, t];
            if (b !== null) {
                if (b < a) [a, b] = [b, a];
                b = Math.min(duration, Math.max(b, a + LOOP_MIN_SECONDS));
                a = Math.min(a, b - LOOP_MIN_SECONDS);
            }
            this.loopA = a;
            this.loopB = b;
            if (point === "B") {
                this.loopOn = true;
                this.jumpToLoopStart();
            }
        },

        toggleLoop() {
            if (this.loopB !== null) this.loopOn = !this.loopOn;
        },

        /**
         * Cada vuelta del temporizador: salta a A si se acaba de cruzar B (devuelve true). Solo al cruzarlo desde
         * antes: buscar más allá de B deja seguir hasta el final, como en un DAW. A menos de LOOP_LOOKAHEAD_SECONDS
         * de B, programa el salto para el instante exacto.
         */
        followLoop(pos) {
            const b = this.loopOn ? this.loopB : Infinity;
            if (loopLastPos < b && pos >= b) {
                this.jumpToLoopStart();
                return true;
            }
            loopLastPos = pos;
            const remaining = b - pos;
            if (!loopTimer && remaining > 0 && remaining <= LOOP_LOOKAHEAD_SECONDS) {
                loopTimer = setTimeout(() => {
                    loopTimer = null;
                    if (this.loopOn) this.jumpToLoopStart();
                }, remaining * 1000);
            }
            return false;
        },

        // Las 4 pistas a A en la misma tarea; si ya se habían detenido (final de la canción), se reanudan
        jumpToLoopStart() {
            this.seekTo((this.loopA / this.totalDurationSeconds) * 100);
            if (this.isPlaying) Object.values(this.howls).forEach((howl) => howl.playing() || howl.play());
        },

        // Pasaje en % de la canción ({ from, to }); solo con A marcado es una línea (from = to)
        get loopSpan() {
            if (this.loopA === null) return null;
            const pct = (t) => Math.min(100, (t / this.totalDurationSeconds) * 100);
            return { from: pct(this.loopA), to: pct(this.loopB ?? this.loopA) };
        },

        // Franja sobre la regla y los carriles, alineada con la onda (como el cabezal). divide-y le pondría borde arriba
        get loopBandStyle() {
            const span = this.loopSpan;
            if (!span || !this.waveformBox) return "display: none";
            const { left, width } = this.waveformBox;
            return `left: ${left + (span.from / 100) * width}px; width: ${((span.to - span.from) / 100) * width}px; border-top-width: 0`;
        },

        get currentTimeDisplay() {
            return formatSecondsToMMSS(this.currentTimeSeconds);
        },

        get totalTimeDisplay() {
            return formatSecondsToMMSS(this.totalDurationSeconds);
        },
    };
};
