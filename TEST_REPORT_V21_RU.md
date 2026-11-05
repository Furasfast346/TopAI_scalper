# TopAI Scalper V21 — отчёт проверки сборки

## Автоматические проверки

| Проверка | Результат |
|---|---:|
| Unit/regression tests (`unittest discover`) | **64/64 passed** |
| Python `compileall` (`src`, `tests`) | OK |
| CLI help (`strategy_replay`, `report`) | OK |
| Shell syntax (`run.sh`, `run-paper-core3.sh`, `run-paper-btc.sh`, `test.sh`) | OK |
| Python wheel (`pip wheel --no-deps --no-build-isolation`) | Built |
| SQLite diagnostic source | `PRAGMA integrity_check = ok` |
| Legacy V20 replay parser | 354 853 features parsed, 0 parse errors |
| Private/live order API source scan | No private/authenticated order endpoints or create-order call found |

## Что тестируют 64 автоматических теста

- расчёт и проверку размеров PAPER-ордеров, биржевые шаги количества и минимальный notional;
- L2 VWAP, недостаточную видимую глубину, комиссии при открытии/закрытии;
- причинные признаки потока сделок и OFI, дедупликацию публичных сделок, receive-clock и сброс стакана;
- анти-chase, impulse → pullback → reclaim, подтверждение order flow и cost hurdle;
- TP/SL, trailing stop, adverse/failure exits, cooldown и дневной лимит;
- Maker Shadow queue approximation, дедупликацию и markout;
- блокировку SQLite, recovery прерванных сессий, WAL backup, компактный ledger и исследовательский replay.

## Ограничения проверки

- Живое подключение к Bybit WebSocket/REST, длительный soak test и реальное биржевое исполнение в этой среде не выполнялись. Попытка startup smoke test не смогла разрешить DNS `api.bybit.com` и `stream.bybit.com` в среде сборки, затем процесс был корректно остановлен.
- Успешные unit tests не доказывают положительное математическое ожидание.
- Replay V20 содержит mid-price snapshots примерно раз в секунду, но не полноценный event-level стакан на каждом изменении. Он не симулирует точную очередь, latency, bid/ask fills, funding или порядок касания TP/SL.
- В replay 354 853 наблюдений было 11 829 сгруппированных candidate episodes, но только 2 distinct episodes прошли все предварительные taker gates. Возможны очень редкие сделки или отсутствие сделок в отдельную ночь.
- Все ордера остаются PAPER; Maker Shadow не отправляет лимитные заявки на биржу и не является точной моделью исполнения.

## Вывод

Сборка технически проходит автоматические проверки и предназначена только для дальнейшего PAPER-исследования. Прибыльность V21 не доказана. Не переводить в live и не увеличивать риск на основании одной ночной сессии.
