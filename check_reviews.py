# Проверка резолвера отзывов wbbasket-CDN на живых корнях из поиска.
# Запуск: ..\opencode-telegram-bot\.venv\Scripts\python.exe check_reviews.py [поисковой_запрос]
import asyncio
import sys

sys.path.insert(0, ".")
import store
import wb_api


async def main() -> None:
    query = sys.argv[1] if len(sys.argv) > 1 else "наушники"
    store.init_db()
    prods, _ = await wb_api.search(query)
    roots: list[int] = []
    for p in prods:
        r = int(p.get("root") or 0)
        if r and r not in roots:
            roots.append(r)
        if len(roots) >= 3:
            break
    bad = 0
    for root in roots:
        revs, _, _ = await wb_api.reviews(root, limit=5)
        with_text = sum(1 for r in revs if r["text"])
        print(f"root={root} всего={len(revs)} с_текстом={with_text}")
        if not revs:
            bad += 1
    print("OK" if bad == 0 else f"ПРОБЛЕМ: {bad} корней без отзывов")
    sys.exit(0 if bad == 0 else 1)


asyncio.run(main())
