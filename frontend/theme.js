// ======================================
// Pralnya Vdoma Mini App — тема в стилі сайту (2026-11-27)
// Палітра та шрифти взяті з сайту (pralnyavdoma/style/site.css):
// теплий білий фон, камінь, графіт, золотистий акцент.
//
// Палітра Tailwind (класи blue/indigo/gray/slate → кольори сайту) тепер у
// tools/css/tailwind.config.js і зібрана у frontend/tailwind.css.
// Тут лишились кольори панелей Telegram.
// ======================================

(function () {
    var stone = { 50: "#f6f3ee" }; // --bg сайту

    // Кольори верхньої/нижньої панелі Telegram під фон застосунку
    var tg = window.Telegram && window.Telegram.WebApp;
    if (tg && tg.isVersionAtLeast) {
        try {
            if (tg.isVersionAtLeast("6.1")) {
                tg.setHeaderColor(stone[50]);
                tg.setBackgroundColor(stone[50]);
            }
            if (tg.isVersionAtLeast("7.10") && tg.setBottomBarColor) {
                tg.setBottomBarColor("#ffffff");
            }
        } catch (e) { /* старий клієнт Telegram — залишаємо стандартні кольори */ }
    }
})();
