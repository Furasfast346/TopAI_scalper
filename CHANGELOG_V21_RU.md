# TopAI Scalper V21.0.0 — изменения

## Торговая логика

- Добавлен строгий anti-chase для направленных входов у локальных экстремумов.
- Поздний вход допускается только после наблюдаемой последовательности импульс → pullback → reclaim и повторного подтверждения по tape/book.
- Требования к impulse, retracement и reclaim читаются из `Settings.rocket_*`, а не остаются неиспользуемыми параметрами.
- Скоринговые пороги по режимам читаются из `score_threshold_*`.
- Для runtime истории входа используется `received_monotonic_ms`, чтобы остановка/дрейф Bybit matching-engine timestamp не ломали временную оценку pullback.
- Комиссии и slippage остаются в screening и L2 repricing. V21 не снимает экономические ограничения и не пытается увеличить число сделок за счёт отрицательного expectancy.

## Хранение и диагностика

- Полный JSON признаков сохраняется в `market_observations` один раз; `trade_decisions.features_json` содержит `{}` как компактный журнал.
- `research_only` не форсирует запись на каждом feature-evaluation цикле; запись идёт по штатному snapshot interval.
- Для raw public trades сохранён bounded retention (500 000 записей по умолчанию).
- Replay умеет читать новую схему V21 и диагностические V20-экспорты, где feature JSON сохранён только в `trade_decisions`.
- Новый database path по умолчанию: `data/topai_v21_core3_paper.sqlite3`.

## Что намеренно не заявляется

- Maker shadow не считается реальным биржевым лимитным исполнением.
- Не заявляется прибыльность или доказанное положительное математическое ожидание.
- Не выполнялся live Bybit integration test, soak test или full tick-level executable backtest.
