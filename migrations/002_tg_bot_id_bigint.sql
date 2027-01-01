-- 002：Telegram Bot ID 超过 int32 上限（新 Bot 号段如 8588466720），改为 bigint
ALTER TABLE public.audiobook_chapters
    ALTER COLUMN telegram_bot_id TYPE bigint;
