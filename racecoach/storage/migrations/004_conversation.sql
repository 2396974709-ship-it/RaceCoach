-- 会话和消息只记录展示顺序。回答正文沿用 job 中已审核的报告。
CREATE TABLE conversation (
  id VARCHAR(128) PRIMARY KEY,
  profile_id BIGINT NOT NULL,
  title VARCHAR(128) NOT NULL DEFAULT '新对话',
  summary_json LONGTEXT CHECK(summary_json IS NULL OR (JSON_VALID(summary_json) AND JSON_TYPE(summary_json)='OBJECT')),
  summarized_until BIGINT NOT NULL DEFAULT 0 CHECK(summarized_until>=0),
  version BIGINT NOT NULL DEFAULT 1 CHECK(version>0),
  created_at DATETIME(3) NOT NULL,
  updated_at DATETIME(3) NOT NULL,
  INDEX ix_recent(profile_id,updated_at,id),
  FOREIGN KEY(profile_id) REFERENCES profile(id)
) COMMENT='RaceCoach v4 conversation';

-- 一次确认可以产生新任务，turn_id 仍指向最初的问题。
CREATE TABLE conversation_message (
  id VARCHAR(128) PRIMARY KEY,
  conversation_id VARCHAR(128) NOT NULL,
  sequence_no BIGINT NOT NULL CHECK(sequence_no>0),
  turn_id VARCHAR(128) NOT NULL,
  role VARCHAR(16) NOT NULL,
  content TEXT,
  job_id VARCHAR(128) NOT NULL,
  created_at DATETIME(3) NOT NULL,
  CHECK((role='user' AND content IS NOT NULL AND CHAR_LENGTH(content)>0) OR
        (role='assistant' AND content IS NULL)),
  UNIQUE(conversation_id,sequence_no),
  UNIQUE(job_id,role),
  INDEX ix_turn(conversation_id,turn_id,sequence_no),
  FOREIGN KEY(conversation_id) REFERENCES conversation(id) ON DELETE CASCADE,
  FOREIGN KEY(job_id) REFERENCES job(id)
) COMMENT='RaceCoach v4 conversation_message';
