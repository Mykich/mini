# Стилі Mini App (Tailwind)

`frontend/tailwind.css` — готовий файл стилів. Його **не редагують вручну**: він збирається з класів,
які є в `frontend/index.html` і `frontend/app.js`.

Коли перезбирати: якщо в `index.html` або `app.js` з'явився новий клас Tailwind
(наприклад `text-green-700`), а на екрані він не працює.

```powershell
cd tools/css
npx -y tailwindcss@3.4.17 -c tailwind.config.js -i input.css -o ../../frontend/tailwind.css --minify
```

Потрібен Node.js (`node --version`). Після збірки змініть `?v=` у `index.html` біля `tailwind.css`,
щоб Telegram не показував стару версію.

Палітра (кольори сайту для класів blue/indigo/gray/slate) — у `tailwind.config.js`.
Раніше Tailwind вантажився з cdn.tailwindcss.com і збирав стилі в браузері при кожному відкритті;
2026-12-07 обчислені стилі всіх екранів порівняно до і після — збігаються.
