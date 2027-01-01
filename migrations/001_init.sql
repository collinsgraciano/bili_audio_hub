-- ═══════════════════════════════════════════════════════════════════════
-- bili_audio_hub 001_init —— Hub 独立库（bili_hub）初始化
-- 仅作用于 Hub 自己的库；与当前项目 audiobook 库无任何关系
-- ═══════════════════════════════════════════════════════════════════════

CREATE TABLE IF NOT EXISTS public.hub_settings (
    setting_key   text PRIMARY KEY,
    setting_value text,
    is_secret     boolean NOT NULL DEFAULT false,
    updated_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.hub_channels (
    id                    bigserial PRIMARY KEY,
    mid                   bigint NOT NULL UNIQUE,
    name                  text NOT NULL DEFAULT '',
    space_url             text NOT NULL,
    enabled               boolean NOT NULL DEFAULT true,
    auto_scan             boolean NOT NULL DEFAULT true,
    scan_interval_minutes integer NOT NULL DEFAULT 360,
    max_videos            integer NOT NULL DEFAULT 0,
    title_include         text NOT NULL DEFAULT '',
    title_exclude         text NOT NULL DEFAULT '',
    min_duration_seconds  integer NOT NULL DEFAULT 0,
    auto_enqueue          boolean NOT NULL DEFAULT true,
    last_scan_at          timestamptz,
    last_scan_status      varchar(16),
    last_scan_error       text,
    video_total           integer NOT NULL DEFAULT 0,
    book_total            integer NOT NULL DEFAULT 0,
    created_at            timestamptz NOT NULL DEFAULT now(),
    updated_at            timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.hub_scan_runs (
    run_id          bigserial PRIMARY KEY,
    channel_mid     bigint NOT NULL,
    trigger         varchar(16) NOT NULL DEFAULT 'manual',
    status          varchar(16) NOT NULL DEFAULT 'running',
    pages_fetched   integer NOT NULL DEFAULT 0,
    videos_seen     integer NOT NULL DEFAULT 0,
    videos_new      integer NOT NULL DEFAULT 0,
    videos_enqueued integer NOT NULL DEFAULT 0,
    videos_skipped  integer NOT NULL DEFAULT 0,
    error_code      varchar(32),
    error_message   text,
    started_at      timestamptz NOT NULL DEFAULT now(),
    finished_at     timestamptz
);
CREATE INDEX IF NOT EXISTS idx_hub_scan_runs_channel ON public.hub_scan_runs (channel_mid, run_id DESC);

CREATE TABLE IF NOT EXISTS public.hub_videos (
    id               bigserial PRIMARY KEY,
    bvid             varchar(20) NOT NULL UNIQUE,
    aid              bigint,
    book_id          text NOT NULL UNIQUE,
    channel_id       bigint REFERENCES public.hub_channels(id),
    mid              bigint,
    owner_name       text,
    title            text,
    description      text,
    cover_url        text,
    pubdate          timestamptz,
    duration_seconds integer,
    tname            text,
    source_url       text NOT NULL,
    discover_source  varchar(16) NOT NULL DEFAULT 'channel',
    status           varchar(16) NOT NULL DEFAULT 'discovered',
    page_count       integer NOT NULL DEFAULT 0,
    chapter_count    integer NOT NULL DEFAULT 0,
    priority         smallint NOT NULL DEFAULT 100,
    skip_reason      varchar(32),
    error_code       varchar(32),
    error_message    text,
    meta             jsonb NOT NULL DEFAULT '{}'::jsonb,
    synced_at        timestamptz,
    sync_hash        varchar(64),
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    probed_at        timestamptz,
    done_at          timestamptz
);
CREATE INDEX IF NOT EXISTS idx_hub_videos_channel ON public.hub_videos (channel_id, status);
CREATE INDEX IF NOT EXISTS idx_hub_videos_status  ON public.hub_videos (status, priority);

CREATE TABLE IF NOT EXISTS public.hub_parts (
    id               bigserial PRIMARY KEY,
    video_id         bigint NOT NULL REFERENCES public.hub_videos(id) ON DELETE CASCADE,
    bvid             varchar(20) NOT NULL,
    page             integer NOT NULL,
    cid              bigint,
    part_title       text NOT NULL DEFAULT '',
    duration_seconds integer,
    chapter_count    smallint NOT NULL DEFAULT 1,
    created_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (bvid, page)
);

CREATE TABLE IF NOT EXISTS public.books (
    book_id          text PRIMARY KEY,
    book_name        text NOT NULL,
    author           text,
    category         text NOT NULL DEFAULT 'B站有声书',
    total_chapters   integer NOT NULL DEFAULT 0,
    book_data        jsonb,
    tags             jsonb NOT NULL DEFAULT '[]'::jsonb,
    status           text NOT NULL DEFAULT '',
    book_status      varchar(50) NOT NULL DEFAULT 'pending',
    note             text,
    source           varchar(20) NOT NULL DEFAULT 'bilibili',
    source_url       text,
    external_id      varchar(64),
    duration_seconds integer,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    deleted_at       timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_books_external ON public.books (external_id)
    WHERE external_id IS NOT NULL AND deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_books_source_created ON public.books (source, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_books_deleted_at ON public.books (deleted_at);

CREATE TABLE IF NOT EXISTS public.audiobook_chapters (
    book_id                text NOT NULL,
    chapter_id             varchar(24) NOT NULL,
    book_name              text NOT NULL,
    chapter_name           text NOT NULL,
    audio_url              text,
    page                   integer NOT NULL DEFAULT 1,
    seg_no                 smallint NOT NULL DEFAULT 1,
    duration_seconds       integer,
    segment_start_seconds  integer,
    segment_end_seconds    integer,
    telegram_file_id       text,
    telegram_message_id    bigint,
    telegram_bot_id        bigint,
    telegram_bot_user_id   bigint,
    upload_status          varchar(20) NOT NULL DEFAULT 'pending',
    uploaded_at            timestamptz,
    hf_url                 text,
    hf_status              varchar(20) NOT NULL DEFAULT 'pending',
    hf_uploaded_at         timestamptz,
    size_bytes             bigint,
    content_sha256         varchar(64),
    stage                  varchar(20),
    worker_id              varchar(64),
    claimed_at             timestamptz,
    attempt_count          smallint NOT NULL DEFAULT 0,
    error_message          text,
    created_at             timestamptz NOT NULL DEFAULT now(),
    updated_at             timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (book_id, chapter_id)
);
CREATE INDEX IF NOT EXISTS idx_chapters_book ON public.audiobook_chapters (book_id);
CREATE INDEX IF NOT EXISTS idx_chapters_incomplete ON public.audiobook_chapters (book_id)
    WHERE NOT (upload_status = 'uploaded' AND hf_status = 'uploaded');

CREATE TABLE IF NOT EXISTS public.hub_jobs (
    job_id           bigserial PRIMARY KEY,
    job_type         varchar(24) NOT NULL DEFAULT 'ingest_chapter',
    book_id          text,
    chapter_id       varchar(24),
    bvid             varchar(20),
    channel_mid      bigint,
    payload          jsonb NOT NULL DEFAULT '{}'::jsonb,
    status           varchar(16) NOT NULL DEFAULT 'queued',
    priority         smallint NOT NULL DEFAULT 100,
    attempt          smallint NOT NULL DEFAULT 0,
    max_attempts     smallint NOT NULL DEFAULT 4,
    worker_id        varchar(64),
    claimed_at       timestamptz,
    heartbeat_at     timestamptz,
    lease_expires_at timestamptz,
    next_run_at      timestamptz NOT NULL DEFAULT now(),
    error_stage      varchar(20),
    error_code       varchar(32),
    error_message    text,
    result           jsonb,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    finished_at      timestamptz
);
CREATE INDEX IF NOT EXISTS idx_hub_jobs_ready   ON public.hub_jobs (job_type, status, priority, next_run_at);
CREATE INDEX IF NOT EXISTS idx_hub_jobs_worker  ON public.hub_jobs (worker_id, status);
CREATE INDEX IF NOT EXISTS idx_hub_jobs_book    ON public.hub_jobs (book_id, chapter_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_hub_jobs_active_chapter
    ON public.hub_jobs (job_type, book_id, chapter_id)
    WHERE job_type = 'ingest_chapter' AND status IN ('queued', 'leased', 'running');
CREATE UNIQUE INDEX IF NOT EXISTS uq_hub_jobs_active_scan
    ON public.hub_jobs (job_type, channel_mid)
    WHERE job_type = 'scan_channel' AND status IN ('queued', 'leased', 'running');

CREATE TABLE IF NOT EXISTS public.hub_workers (
    worker_id       varchar(64) PRIMARY KEY,
    display_name    text NOT NULL DEFAULT '',
    token_hash      varchar(64) NOT NULL,
    runtime         varchar(16) NOT NULL DEFAULT 'colab',
    version         varchar(40),
    capabilities    jsonb NOT NULL DEFAULT '{}'::jsonb,
    slots           smallint NOT NULL DEFAULT 1,
    status          varchar(16) NOT NULL DEFAULT 'online',
    total_jobs      integer NOT NULL DEFAULT 0,
    success_jobs    integer NOT NULL DEFAULT 0,
    failed_jobs     integer NOT NULL DEFAULT 0,
    last_seen_at    timestamptz,
    last_job_at     timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.hub_job_logs (
    id         bigserial PRIMARY KEY,
    job_id     bigint NOT NULL,
    worker_id  varchar(64),
    attempt    smallint,
    level      varchar(8) NOT NULL DEFAULT 'INFO',
    stage      varchar(20),
    message    text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_hub_job_logs_job ON public.hub_job_logs (job_id, id);

CREATE TABLE IF NOT EXISTS public.hub_audit_logs (
    id          bigserial PRIMARY KEY,
    actor       varchar(80) NOT NULL,
    action      varchar(48) NOT NULL,
    entity_type varchar(24),
    entity_id   text,
    book_id     text,
    detail      jsonb NOT NULL DEFAULT '{}'::jsonb,
    ip          inet,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_hub_audit_book ON public.hub_audit_logs (book_id, id);
CREATE INDEX IF NOT EXISTS idx_hub_audit_time ON public.hub_audit_logs (created_at DESC);

CREATE TABLE IF NOT EXISTS public.hub_sync_log (
    id            bigserial PRIMARY KEY,
    book_id       text NOT NULL,
    action        varchar(16) NOT NULL DEFAULT 'push',
    content_hash  varchar(64),
    chapters      integer NOT NULL DEFAULT 0,
    error_message text,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_hub_sync_book ON public.hub_sync_log (book_id, id DESC);
