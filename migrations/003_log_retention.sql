-- ═══════════════════════════════════════════════════════════════════════
-- 003：日志保留期清理
--   - hub_job_logs  保留 JOB_LOG_RETENTION_DAYS  天（默认 7，0 = 不清理）
--   - hub_audit_logs 保留 AUDIT_RETENTION_DAYS  天（默认 10，0 = 不清理）
--   由 Hub 看门狗按小时节流分批 DELETE（见 hub/services/jobs.py::watchdog）；
--   保留天数在管理台「配置中心」或 config/.env.local 调整，Hub 立即生效。
-- 说明：
--   - hub_audit_logs 已有 idx_hub_audit_time (created_at DESC)，按时间清理可直接走索引；
--   - hub_job_logs 此前只有 (job_id, id)，按 created_at 范围删除会全表扫描，
--     这里补 (created_at, id) 索引，兼顾「按时间范围扫描」与「按时间排序分批 LIMIT」。
-- ═══════════════════════════════════════════════════════════════════════

CREATE INDEX IF NOT EXISTS idx_hub_job_logs_created
    ON public.hub_job_logs (created_at, id);
