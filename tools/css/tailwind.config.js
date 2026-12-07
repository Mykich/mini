// Конфіг Tailwind для Mini App (2026-12-07).
// Раніше Tailwind підключався з cdn.tailwindcss.com і збирав стилі в браузері при кожному відкритті.
// Тепер стилі збираються заздалегідь у frontend/tailwind.css — див. tools/css/README.md.
// Палітра — та сама, що була в frontend/theme.js (кольори сайту): класи blue/indigo/gray/slate
// у розмітці отримують кольори сайту без зміни HTML.

const stone = {
    50: "#f6f3ee", 100: "#ece6dc", 200: "#dcd4c7", 300: "#c9bfb0", 400: "#9b948a",
    500: "#6f706b", 600: "#5d625f", 700: "#454a49", 800: "#2f3436", 900: "#1f2326",
};
const accent = {
    50: "#f4efe7", 100: "#ebe2d4", 200: "#dccdb6", 300: "#c4ac8b", 400: "#a68a66",
    500: "#8a6d4b", 600: "#1f2a33", 700: "#34414d", 800: "#18212a", 900: "#10171d",
};
const shadow = "0 1px 2px rgba(31,35,38,.04), 0 8px 24px rgba(31,35,38,.06)";

module.exports = {
    content: [
        __dirname + "/../../frontend/index.html",
        __dirname + "/../../frontend/app.js",
    ],
    theme: {
        extend: {
            colors: { blue: accent, indigo: accent, sky: accent, gray: stone, slate: stone },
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
