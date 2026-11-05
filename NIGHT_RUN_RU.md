# Ночной прогон TopAI V21 (PAPER)

## Перед запуском

1. Останови все процессы V20/V19 (`Ctrl+C` в терминалах, где они работают).
2. Не запускай два PAPER-процесса одновременно на одной сессии рынка.
3. Распакуй V21 в отдельную папку и проверь тесты.

```bash
unzip TopAI_V21_PAPER.zip
cd topai_scalper_v21
chmod +x *.sh
./test.sh
```

## Запуск BTC/ETH/SOL

```bash
./run-paper-core3.sh
```

Новый ledger: `data/topai_v21_core3_paper.sqlite3`. Не копируй в него старую базу.

Первые 120 секунд бот прогревает rolling history. В PAPER он использует только публичные данные Bybit; реальные ордера не отправляются.

## Как оставить Ubuntu бодрствовать

Временно запрети systemd sleep targets:

```bash
sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target
```

Вернуть исходное поведение:

```bash
sudo systemctl unmask sleep.target suspend.target hibernate.target hybrid-sleep.target
```

Альтернатива без изменения системных настроек — запустить сам бот под systemd inhibitor:

```bash
systemd-inhibit --what=sleep --mode=block ./run-paper-core3.sh
```

В этом случае блокировка сна действует только пока работает бот.

## Остановка и отчёт

Останови `Ctrl+C`, дождись завершения checkpoint. Затем выполни:

```bash
python -m topai_scalper.reporting.report data/topai_v21_core3_paper.sqlite3 --export data/exports
python -m topai_scalper.reporting.backup data/topai_v21_core3_paper.sqlite3
```

Не удаляй исходную базу. Для передачи на анализ используй свежий `data/backups/*.sqlite3` или компактный экспорт диагностической утилитой.

## Что считать успехом

Не количество сделок. В первую очередь смотри на net expectancy после fees/slippage, profit factor, средний win/loss, MFE/MAE, причины закрытия, adverse excursion и достоверность L2 fills. Одна ночь — небольшая выборка, а не доказательство прибыльности.
