-- 旧档案保留空值。一次 ALTER 同时新增两列，便于中断后核对。
ALTER TABLE profile
 ADD COLUMN recent_stage ENUM('base','build','specific','recovery','unknown') NULL,
 ADD COLUMN stage_duration ENUM('lt2w','2to4w','1to2m','2to3m','3plus','unknown') NULL;
