# SQL queries — TopAI Scalper V21

```sql
-- Итог по каждому символу
SELECT symbol, COUNT(*) AS n,
       ROUND(SUM(CAST(gross_pnl AS REAL)), 4) AS gross,
       ROUND(SUM(CAST(fees AS REAL)), 4) AS fees,
       ROUND(SUM(CAST(net_pnl AS REAL)), 4) AS net
FROM trades GROUP BY symbol ORDER BY net DESC;

-- Горизонт, который стратегия назначила каждой позиции
SELECT holding_horizon_s, COUNT(*) AS n,
       ROUND(AVG(duration_s), 1) AS avg_duration_s,
       ROUND(AVG(mfe_bps), 2) AS avg_mfe,
       ROUND(AVG(mae_bps), 2) AS avg_mae,
       ROUND(SUM(CAST(net_pnl AS REAL)), 4) AS net
FROM trades GROUP BY holding_horizon_s ORDER BY holding_horizon_s;

-- Результат по режиму и стратегии
SELECT symbol, regime, mode, COUNT(*) AS n,
       ROUND(SUM(CAST(gross_pnl AS REAL)), 4) AS gross,
       ROUND(SUM(CAST(fees AS REAL)), 4) AS fees,
       ROUND(SUM(CAST(net_pnl AS REAL)), 4) AS net
FROM trades GROUP BY symbol, regime, mode ORDER BY net DESC;

-- Post-Only: fill status и markout после заполнения
SELECT symbol, side, status, COUNT(*) AS n,
       ROUND(AVG(markout_5s_net_bps), 2) AS m5,
       ROUND(AVG(markout_15s_net_bps), 2) AS m15,
       ROUND(AVG(markout_30s_net_bps), 2) AS m30,
       ROUND(AVG(markout_60s_net_bps), 2) AS m60
FROM post_only_probes
GROUP BY symbol, side, status
ORDER BY n DESC;

-- Сколько Post-Only заявок прошло очередь полностью / частично / не заполнилось
SELECT status, COUNT(*) AS n,
       ROUND(100.0 * COUNT(*) / (SELECT COUNT(*) FROM post_only_probes), 2) AS pct
FROM post_only_probes GROUP BY status ORDER BY n DESC;

-- Из каких инструментов состояла выбранная вселенная
SELECT ts, details FROM bot_events
WHERE event='UNIVERSE_SELECTION' ORDER BY id DESC LIMIT 5;

-- Частые блокировки стратегии
SELECT reason, COUNT(*) AS n
FROM trade_decisions GROUP BY reason ORDER BY n DESC LIMIT 30;

-- Результаты по стадии импульса (early / mid / pullback reclaim)
SELECT entry_timing, COUNT(*) AS n,
       ROUND(SUM(CAST(gross_pnl AS REAL)), 4) AS gross,
       ROUND(SUM(CAST(fees AS REAL)), 4) AS fees,
       ROUND(SUM(CAST(net_pnl AS REAL)), 4) AS net,
       ROUND(AVG(pullback_depth_bps), 2) AS avg_pullback_bps
FROM trades GROUP BY entry_timing ORDER BY net DESC;

-- Причины, связанные с поздним входом и ожиданием отката
SELECT reason, COUNT(*) AS n
FROM trade_decisions
WHERE reason IN ('late_impulse_wait_pullback', 'impulse_decelerating_wait_pullback',
                 'rocket_pullback_wait_reclaim')
GROUP BY reason ORDER BY n DESC;

-- Закрытые сделки с признаками входа
SELECT symbol, side, regime, mode, entry_timing, pullback_depth_bps, holding_horizon_s,
       gross_pnl, fees, net_pnl, exit_reason, duration_s,
       mfe_bps, mae_bps, mfe_60s_bps, mfe_120s_bps, mfe_180s_bps, mfe_300s_bps,
       entry_features_json
FROM trades ORDER BY id DESC LIMIT 100;
```

Post-Only таблица является shadow-экспериментом. Fill logic использует видимую очередь на L2 и агрессивные принты; individual order IDs, cancellation priority и точный queue priority неизвестны. Поэтому fill rate и markout — исследовательские оценки, не доказательство будущего исполнения.
