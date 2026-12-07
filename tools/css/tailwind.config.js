// Конфіг Tailwind для Mini App (2026-12-07).
// Раніше Tailwind підключався з cdn.tailwindcss.com і збирав стилі в браузері при кожному відкритті.
// Тепер стилі збираються заздалегідь у frontend/tailwind.css — див. tools/css/README.md.
// Палітра — кольори сайту: класи blue/indigo/gray/slate/white у розмітці отримують їх без зміни HTML.

// Кольори — CSS-змінні (frontend/style.css, блок «ПАЛІТРА»): світла тема в :root,
// темна — html.tg-dark (вмикає theme.js за налаштуванням Telegram). Значення змінних — «R G B».
const scale = (name) => Object.fromEntries(
    [50, 100, 200, 300, 400, 500, 600, 700, 800, 900].map((n) => [n, `rgb(var(--pv-${name}-${n}) / <alpha-value>)`])
);
const stone = scale("stone");
const accent = scale("accent");
const shadow = "0 1px 2px rgba(31,35,38,.04), 0 8px 24px rgba(31,35,38,.06)";

module.exports = {
    content: [
        __dirname + "/../../frontend/index.html",
        __dirname + "/../../frontend/app.js",
    ],
    theme: {
        extend: {
            colors: {
                blue: accent, indigo: accent, sky: accent, gray: stone, slate: stone,
                white: "rgb(var(--pv-white) / <alpha-value>)",
            },
            fontFamily: {
                sans: ["Manrope", "system-ui", "-apple-system", "Segoe UI", "Roboto", "sans-serif"],
                serif: ["Cormorant Garamond", "Georgia", "Times New Roman", "serif"],
            },
            borderRadius: { "2xl": "16px", "3xl": "20px" },
            boxShadow: {
                sm: "0 1px 2px rgba(31,35,38,.05)",
                DEFAULT: shadow,
                md: shadow,
                lg: "0 2px 4px rgba(31,35,38,.04), 0 12px 32px rgba(31,35,38,.08)",
                xl: "0 2px 4px rgba(31,35,38,.05), 0 16px 40px rgba(31,35,38,.10)",
                "2xl": "0 4px 8px rgba(31,35,38,.06), 0 20px 48px rgba(31,35,38,.14)",
            },
        },
    },
};
