// Configuración de Tailwind CSS v3. La compila `python scripts/build_css.py` en frontend/css/tailwind.css:
// la app no depende del CDN de Tailwind (solo para desarrollo, según su documentación) ni de internet.
// Tras añadir o cambiar clases en las plantillas o en app.js, vuelve a compilar (o deja `--watch` abierto).
module.exports = {
    content: ['./frontend/templates/**/*.html', './frontend/js/**/*.js'],
    // Clases que las plantillas componen con Jinja (bg-stem-{{ stem.color }}): el escáner no las ve enteras
    safelist: [{ pattern: /^bg-stem-(vocals|drums|bass|other)$/ }],
    darkMode: 'class',
    theme: {
        extend: {
            fontFamily: {
                sans: ['Inter', 'system-ui', '-apple-system', 'sans-serif'],
            },
            // Colores del tema: variables CSS de style.css (cambian con .dark). Formato
            // 'rgb(var(--x) / <alpha-value>)' para que funcionen los modificadores de opacidad (bg-ink/10).
            colors: {
                window: 'rgb(var(--c-window) / <alpha-value>)',
                sidebar: 'rgb(var(--c-sidebar) / <alpha-value>)',
                card: 'rgb(var(--c-card) / <alpha-value>)',
                ink: {
                    DEFAULT: 'rgb(var(--c-ink) / <alpha-value>)',
                    2: 'rgb(var(--c-ink-2) / <alpha-value>)',
                },
                accent: {
                    DEFAULT: 'rgb(var(--c-accent) / <alpha-value>)',
                    hover: 'rgb(var(--c-accent-hover) / <alpha-value>)',
                    ink: 'rgb(var(--c-accent-ink) / <alpha-value>)',
                },
                // Selección: la activa usa .src-on / .qual-on / .nav-on (style.css); al pasar, bg-select-hover
                select: {
                    hover: 'rgb(var(--c-select-hover) / <alpha-value>)',
                },
                danger: {
                    DEFAULT: 'rgb(var(--c-danger) / <alpha-value>)',
                    fill: 'rgb(var(--c-danger-fill) / <alpha-value>)',
                },
                stem: {
                    vocals: 'rgb(var(--c-stem-vocals) / <alpha-value>)',
                    drums: 'rgb(var(--c-stem-drums) / <alpha-value>)',
                    bass: 'rgb(var(--c-stem-bass) / <alpha-value>)',
                    other: 'rgb(var(--c-stem-other) / <alpha-value>)',
                },
            },
            boxShadow: {
                card: 'var(--shadow-card)',
                raised: 'var(--shadow-raised)',
            },
        },
    },
    // Variantes para pantallas de escritorio con poca altura útil (≤ 1680x1050, laptops, 1366x768...):
    // compactan la vista principal para que botón y progreso queden siempre visibles.
    // Se definen como variantes y NO como 'screens': un screen 'raw' (por altura) desactiva
    // en Tailwind v3 las variantes arbitrarias min-[...] que usa la sala de ensayo.
    plugins: [
        function ({ addVariant }) {
            // 'html &' sube la especificidad para ganar a lg:/xl:, que se emiten después.
            addVariant('compact', '@media (min-width: 768px) and (max-height: 1050px) { html & }');
        },
    ],
};
