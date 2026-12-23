-- v5 先增加新字段，旧 JSON 只在数据逐项核对并提交后移除。
ALTER TABLE profile
  ADD sex VARCHAR(8) CHECK (sex IN ('male','female')),
  ADD birth_year SMALLINT CHECK (birth_year BETWEEN 1900 AND 9999),
  ADD height_cm SMALLINT CHECK (height_cm BETWEEN 1 AND 300),
  ADD weight_g INT CHECK (weight_g BETWEEN 1 AND 999999),
  ADD experience_months SMALLINT CHECK (experience_months BETWEEN 0 AND 1200),
  ADD training_status VARCHAR(16) CHECK (training_status IN ('regular','returning','inactive','unknown')),
  ADD returned_on DATE,
  ADD allow_double BOOLEAN CHECK (allow_double IN (0,1)),
  ADD max_training_days TINYINT CHECK (max_training_days BETWEEN 1 AND 7),
  ADD easy_pace_ms_per_km INT CHECK (easy_pace_ms_per_km BETWEEN 1000 AND 3599000 AND MOD(easy_pace_ms_per_km,1000)=0),
  ADD availability_json JSON CHECK (JSON_TYPE(availability_json)='OBJECT'),
  ADD venues_json JSON CHECK (JSON_TYPE(venues_json)='ARRAY'),
  ADD coros_profile_json JSON CHECK (JSON_TYPE(coros_profile_json)='OBJECT'),
  ADD CONSTRAINT ck_return_date CHECK (returned_on IS NULL OR (training_status IS NOT NULL AND training_status='returning'));

-- 同日多条成绩以首次登记顺序区分，编辑时不改变顺序。业务编号仍沿用原 UUID。
CREATE TABLE athlete_reference (
  id CHAR(36) PRIMARY KEY,
  profile_id BIGINT NOT NULL,
  type VARCHAR(16) NOT NULL,
  category VARCHAR(12),
  measured_on DATE NOT NULL,
  distance_m DECIMAL(7,1),
  time_ms INT,
  source VARCHAR(16),
  start_type VARCHAR(12),
  timing VARCHAR(12),
  exercise_key VARCHAR(64),
  weight_g INT,
  version BIGINT NOT NULL DEFAULT 1 CHECK (version>0),
  entry_order BIGINT NOT NULL AUTO_INCREMENT UNIQUE,
  content_hash CHAR(64) NOT NULL,
  UNIQUE (profile_id,content_hash),
  INDEX ix_race_time (profile_id,distance_m,category,measured_on),
  INDEX ix_strength (profile_id,exercise_key,measured_on),
  FOREIGN KEY (profile_id) REFERENCES profile(id),
  CHECK (
    (type='race_time' AND category IS NOT NULL AND category IN ('measured','estimate','pb')
     AND distance_m IS NOT NULL AND distance_m>0 AND time_ms IS NOT NULL AND time_ms BETWEEN 1 AND 86399999
     AND source IS NOT NULL AND source IN ('competition','test','unknown')
     AND start_type IS NOT NULL AND start_type IN ('standing','blocks','flying','unknown')
     AND timing IS NOT NULL AND timing IN ('manual','electronic','unknown')
     AND (category<>'estimate' OR (source='unknown' AND start_type='unknown' AND timing='unknown'))
     AND exercise_key IS NULL AND weight_g IS NULL)
    OR
    (type='strength_1rm' AND exercise_key IS NOT NULL AND CHAR_LENGTH(exercise_key)>0
     AND weight_g IS NOT NULL AND weight_g BETWEEN 1 AND 1000000 AND category IS NULL
     AND distance_m IS NULL AND time_ms IS NULL AND source IS NULL AND start_type IS NULL AND timing IS NULL)
  )
) COMMENT='RaceCoach v5 athlete_reference';

ALTER TABLE profile DROP COLUMN data_json;
