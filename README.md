# TopAI Scalper V21 — microstructure PAPER build

**Версия:** `21.0.0`  
**Рынок:** Bybit USDT perpetual, только публичные рыночные данные  
**Исполнение:** исключительно PAPER. Приватного API-клиента и отправки реальных ордеров в проекте нет.

## Проверить локально

```bash
python -m pip install -r requirements.txt
PYTHONPATH=src python -m unittest discover -s tests
```

Тестам не нужно подключение к бирже. Отчёт по уже записанной сессии открывает SQLite только для чтения и считает сделки и комиссии по одному снимку базы.

## Зачем сделана V21

V20 открыл 53 PAPER-сделки за 24 ч 29 мин и закончил с net PnL −26.50 USDT (13 побед, 40 поражений; win rate 24.5%). 50 из 53 входов были `range_edge_breakout_reduced_size`: стратегия часто покупала у локального максимума или продавала у локального минимума. Комиссии составили 22.73 USDT. Это результат одной сессии, не оценка будущей доходности.

V21 не пытается исправить это искусственным увеличением количества сделок. Основные изменения:

- **Anti-chase:** пробой на локальном экстремуме сам по себе больше не считается входом.
- **Impulse → pullback → reclaim:** у позднего направленного входа должна быть наблюдаемая предшествующая импульсная волна, измеримый откат и повторное подтверждение потоком сделок и стаканом.
- **Receive-clock timing:** локальная история цен для pullback использует монотонное время получения данных, а не потенциально застывающий Bybit `cts`; исторический replay использует `timestamp_ms` как fallback.
- **Умеренные входы:** конфигурационные пороги score и timing применяются явно; риск уменьшается на более зрелых движениях и в переходном режиме.
- **Экономика:** комиссии, спред, slippage и точный L2 VWAP остаются в проверке входа, размере и итоговом net PnL. Мы не ослабляем cost gate ради числа сделок.
- **Компактная БД:** полный JSON признаков хранится один раз в `market_observations`; в `trade_decisions` остаётся компактный журнал решения. `research_only` больше не принудительно пишет запись на каждом 250-миллисекундном цикле.
- **Ограниченное хранилище сделок:** максимум 500 000 raw public trades по умолчанию.

OFI, microprice, L2 depth imbalance, aggressive trade flow и absorption используются как взаимные подтверждения. Их score — это направленная сила, а не калиброванная вероятность. Volatility budget — screening proxy, а не прогноз прибыли.

## Исполнение и ограничения

- Taker PAPER-исполнение оценивается проходом по видимым уровням L2, с комиссией и slippage.
- Post-only module остаётся **shadow research**: он не выставляет реальные лимитные заявки и не создаёт активные PAPER-позиции. Его fills/markouts — приближённая контрфактическая оценка, не реальное место в биржевой очереди.
- Портфельные ограничения, cooldown, daily loss guard и circuit breaker сохранены.
- В V21 нет обучения ML-модели на однодневной выборке: данных одной сессии недостаточно для устойчивого обучения и честной независимой оценки.

## Установка на Ubuntu/Linux

Нужен Python 3.11+.

```bash
git clone https://github.com/Furasfast346/TopAI_scalper.git
cd TopAI_scalper
python -m venv .venv
source .venv/bin/activate
python -m pip install -e .
cp .env.example .env
chmod +x run.sh run-paper-core3.sh run-paper-btc.sh test.sh
./test.sh
```

### Профиль на ночь: BTC, ETH, SOL

Для первого ночного прогона используй именно основной трёхсимвольный PAPER-профиль:

```bash
./run-paper-core3.sh
```

Он использует отдельную базу `data/topai_v21_core3_paper.sqlite3`, до 3 одновременных позиций, 0.05% cash-risk на сделку, 4% notional cap на символ, 12% общий exposure cap и 1% дневной лимит убытка.

### BTC-only профиль

```bash
./run-paper-btc.sh
```

Он использует отдельную базу `data/topai_v21_btc_paper.sqlite3`.

Не запускай V20 параллельно с V21 на тех же символах для одной и той же оценки: сравнение будет загрязнено конкурирующими сессиями. V21 создаёт новую БД; старую базу не копируй в каталог релиза. `.env` и Telegram credentials не входят в архив.

Первичная прогревочная история занимает до 120 секунд. Компьютер должен оставаться включённым. Остановка — `Ctrl+C`; затем дождись строки `Stopped` и завершения checkpoint SQLite.

## Анализ после сессии

```bash
python -m topai_scalper.reporting.report data/topai_v21_core3_paper.sqlite3 --export data/exports
python -m topai_scalper.research.edge_study data/topai_v21_core3_paper.sqlite3
python -m topai_scalper.research.strategy_replay data/topai_v21_core3_paper.sqlite3
python -m topai_scalper.reporting.backup data/topai_v21_core3_paper.sqlite3
```

`strategy_replay` поддерживает старый диагностический экспорт V20 и новую структуру V21. Это диагностика по mid-price snapshots, а не fill-accurate backtest: она не моделирует latency, точный L2 fill, очередь, stop ordering или funding.

## Проверка и честный статус

- Unit/regression tests: см. `TEST_REPORT_V21_RU.md`.
- Python compile и shell syntax checks выполняются перед упаковкой.
- Подключение к живому Bybit WebSocket, REST metadata и длительный soak test в этой среде не выполнялись.
- Положительная out-of-sample net expectancy **не доказана**. V21 — новая гипотеза, которую нужно проверять отдельной PAPER-сессией.
- Replay V20 snapshots новой логикой дал только 2 distinct episodes, прошедших предварительные taker gates за исследованный период. Поэтому нулевая или очень малая частота сделок ночью возможна; не ослабляй cost gate вручную ради активности.
- Малая частота taker-входов возможна и предпочтительнее входов, у которых ожидаемого движения недостаточно для покрытия издержек.

## Внешние алгоритмические ориентиры

- Cont, Kukanov & Stoikov, *The Price Impact of Order Book Events*: https://academic.oup.com/jfec/article-abstract/12/1/47/816163
- Stoikov, *The Micro-Price: A High Frequency Estimator of Future Prices*: https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2970694
- NautilusTrader Bybit L2 replay tutorial: https://nautilustrader.io/docs/latest/tutorials/backtest_orderbook_bybit/
- Hummingbot Avellaneda–Stoikov documentation: https://hummingbot.org/strategies/v1-strategies/avellaneda-market-making/
