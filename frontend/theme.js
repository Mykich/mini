// ======================================
// Pralnya Vdoma Mini App — світла / темна тема (2026-12-07)
// Палітра — CSS-змінні у style.css (блок «ПАЛІТРА»), класи Tailwind беруть кольори з них.
// Тут лише вмикаємо темну тему (html.tg-dark), коли в Telegram темна тема,
// і фарбуємо панелі Telegram під фон застосунку.
// Перевірка в браузері без Telegram: ?theme=dark або ?theme=light в адресі.
// ======================================

(function () {
    var COLORS = {
        light: { bg: "#f6f3ee", bottom: "#ffffff" },
        dark:  { bg: "#15181b", bottom: "#1f2327" }
    };
    var tg = window.Telegram && window.Telegram.WebApp;

    function wantedScheme() {
        var forced = new URLSearchParams(location.search).get("theme");
        if (forced === "dark" || forced === "light") return forced;
        if (tg && tg.initData && tg.colorScheme) return tg.colorScheme;
        return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
    }

    function apply() {
        var scheme = wantedScheme();
        document.documentElement.classList.toggle("tg-dark", scheme === "dark");
        var c = COLORS[scheme];
        var meta = document.querySelector('meta[name="theme-color"]');
        if (meta) meta.setAttribute("content", c.bg);
        if (tg && tg.isVersionAtLeast) {
            try {
                if (tg.isVersionAtLeast("6.1")) {
                    tg.setHeaderColor(c.bg);
                    tg.setBackgroundColor(c.bg);
                }
                if (tg.isVersionAtLeast("7.10") && tg.setBottomBarColor) {
                    tg.setBottomBarColor(c.bottom);
                }
            } catch (e) { /* старий клієнт Telegram — залишаємо стандартні кольори */ }
        }
    }

    apply();
    if (tg && tg.onEvent) tg.onEvent("themeChanged", apply);
})();
