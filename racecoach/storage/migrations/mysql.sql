-- RaceCoach MySQL 8.0.23+。库使用 InnoDB、utf8mb4_0900_bin，编号严格区分大小写。
-- JSON 以原始文本存储并验证结构，迁移和读取不改变已签名的内容与数值精度。
CREATE TABLE racecoach_schema (
  id INT PRIMARY KEY,
  version INT NOT NULL,
  fingerprint CHAR(64) NOT NULL,
  legacy_digest CHAR(64) NULL,
  CHECK (id=1)
);

-- 本机只保留一份运动员档案。安全状态编号用于区分暂停前后的计划。
CREATE TABLE profile (
  id BIGINT PRIMARY KEY CHECK(id=1),
  version BIGINT NOT NULL CHECK(version>0),
  timezone VARCHAR(100) NOT NULL,
  safety_state VARCHAR(128) NOT NULL CHECK(safety_state IN ('clear','paused')),
  safety_epoch BIGINT NOT NULL CHECK(safety_epoch>=0),
  data_json LONGTEXT NOT NULL CHECK(json_valid(data_json) AND json_type(data_json)='OBJECT')
);

-- 同一份备赛安排的主项、版本及当前启用的课表。
CREATE TABLE race_goal (
  id VARCHAR(128) PRIMARY KEY NOT NULL,
  profile_id BIGINT NOT NULL,
  version BIGINT NOT NULL DEFAULT 1 CHECK(version>0),
  primary_event_m BIGINT NOT NULL CHECK(primary_event_m IN (800,1500,3000,5000,10000)),
  active_revision_id VARCHAR(128),
  FOREIGN KEY(profile_id) REFERENCES profile(id)
);

-- 一场具体比赛或一个比赛轮次。同一天用顺序号排序，未公布的开跑时间可以留空。
CREATE TABLE race_entry (
  id VARCHAR(128) PRIMARY KEY NOT NULL,
  goal_id VARCHAR(128) NOT NULL,
  event_m BIGINT NOT NULL CHECK(event_m IN (800,1500,3000,5000,10000)),
  stage VARCHAR(128) NOT NULL CHECK(stage IN ('single','heat','semifinal','final')),
  local_date DATE NOT NULL,
  local_start_time VARCHAR(128) CHECK(local_start_time IS NULL OR (
    local_start_time REGEXP '^[0-2][0-9]:[0-5][0-9]$'
    AND substr(local_start_time,1,2) BETWEEN '00' AND '23'
  )),
  seq_in_day BIGINT NOT NULL CHECK(seq_in_day>0),
  status VARCHAR(128) NOT NULL CHECK(status IN ('scheduled','pending_qualification','completed','withdrawn')),
  target_time_ms BIGINT CHECK(target_time_ms IS NULL OR
    (target_time_ms>0)),
  UNIQUE(goal_id,local_date,seq_in_day),
  FOREIGN KEY(goal_id) REFERENCES race_goal(id)
);

-- 一堂实际活动的身份。高驰来源通过本地档案、账号和高驰活动编号去重。
CREATE TABLE activity (
  id VARCHAR(128) PRIMARY KEY NOT NULL,
  profile_id BIGINT NOT NULL,
  source VARCHAR(35) NOT NULL,
  account_ref VARCHAR(220) NOT NULL DEFAULT '',
  external_id VARCHAR(300),
  merged_into_activity_id VARCHAR(128),
  CHECK(merged_into_activity_id IS NULL OR merged_into_activity_id<>id),
  CHECK(source<>'coros' OR (account_ref<>'' AND external_id IS NOT NULL AND external_id<>'')),
  UNIQUE(profile_id,source,account_ref,external_id),
  FOREIGN KEY(profile_id) REFERENCES profile(id),
  FOREIGN KEY(merged_into_activity_id) REFERENCES activity(id)
);

-- 同一活动的内容历史。来源记录与手工记录各存一版，补录引用此前的高驰来源版本。
CREATE TABLE activity_revision (
  activity_id VARCHAR(128) NOT NULL,
  version BIGINT NOT NULL CHECK(version>0),
  kind VARCHAR(32) NOT NULL CHECK(kind IN ('source','manual','supplement')),
  base_version BIGINT,
  timezone VARCHAR(100) NOT NULL,
  local_date DATE NOT NULL,
  starts_at VARCHAR(128),
  duration_ms BIGINT CHECK(duration_ms IS NULL OR (duration_ms>0)),
  distance_m BIGINT CHECK(distance_m IS NULL OR (distance_m>=0)),
  content_hash VARCHAR(96) NOT NULL,
  data_json LONGTEXT NOT NULL CHECK(json_valid(data_json) AND json_type(data_json)='OBJECT'),
  PRIMARY KEY(activity_id,version),
  FOREIGN KEY(activity_id,base_version) REFERENCES activity_revision(activity_id,version),
  ends_at VARCHAR(128),
  CHECK (ends_at IS NULL OR (kind <> 'supplement' AND (starts_at IS NULL OR ends_at >= starts_at))),
  CHECK((kind IN ('source','manual') AND base_version IS NULL)
     OR (kind='supplement' AND base_version IS NOT NULL AND base_version<version
        AND starts_at IS NULL AND duration_ms IS NULL AND distance_m IS NULL)),
  FOREIGN KEY(activity_id) REFERENCES activity(id)
);

-- 保存待核对内容。确认时同时写下活动编号和已确认版本，方便追溯。
CREATE TABLE intake_draft (
  id VARCHAR(128) PRIMARY KEY NOT NULL,
  profile_id BIGINT NOT NULL,
  version BIGINT NOT NULL CHECK(version>0),
  state VARCHAR(128) NOT NULL CHECK(state IN ('open','confirmed','canceled','expired')),
  activity_id VARCHAR(128),
  confirmed_revision BIGINT,
  expires_at VARCHAR(128) NOT NULL,
  data_json LONGTEXT NOT NULL CHECK(json_valid(data_json) AND json_type(data_json)='OBJECT'),
  CHECK((state='confirmed')=(activity_id IS NOT NULL)
    AND (state='confirmed')=(confirmed_revision IS NOT NULL)),
  UNIQUE(activity_id,confirmed_revision),
  FOREIGN KEY(activity_id,confirmed_revision) REFERENCES activity_revision(activity_id,version),
  FOREIGN KEY(profile_id) REFERENCES profile(id)
);

-- 按运动员时区、当地周一和版本记下某周训练记录是否齐全。
CREATE TABLE training_week_coverage (
  profile_id BIGINT NOT NULL,
  timezone VARCHAR(100) NOT NULL,
  week_start DATE NOT NULL,
  version BIGINT NOT NULL CHECK(version>0),
  status VARCHAR(128) NOT NULL CHECK(status IN ('complete','incomplete')),
  confirmed_at VARCHAR(128) NOT NULL,
  CHECK(WEEKDAY(week_start)=0),
  PRIMARY KEY(profile_id,timezone,week_start,version),
  FOREIGN KEY(profile_id) REFERENCES profile(id)
);

-- 保存知识来源的版本、内容指纹、书目信息与撤回状态。
CREATE TABLE knowledge_document (
  id VARCHAR(128) PRIMARY KEY NOT NULL,
  source_key VARCHAR(240) NOT NULL,
  version BIGINT NOT NULL CHECK(version>0),
  title VARCHAR(300) NOT NULL CHECK(title<>''),
  content_hash VARCHAR(96) NOT NULL CHECK(content_hash<>''),
  metadata_json LONGTEXT NOT NULL CHECK(json_valid(metadata_json) AND json_type(metadata_json)='OBJECT'),
  withdrawn_at VARCHAR(128),
  UNIQUE(source_key,version)
);

-- 保存可引用的资料片段、原文位置和结构化标签。
CREATE TABLE knowledge_chunk (
  id VARCHAR(128) PRIMARY KEY NOT NULL,
  document_id VARCHAR(128) NOT NULL,
  locator VARCHAR(480) NOT NULL CHECK(locator<>''),
  content_hash VARCHAR(96) NOT NULL CHECK(content_hash<>''),
  content LONGTEXT NOT NULL,
  metadata_json LONGTEXT NOT NULL CHECK(
    json_valid(metadata_json) AND json_type(metadata_json)='OBJECT'
    AND json_extract(metadata_json,'$.schema_version') IS NOT NULL),
  withdrawn_at VARCHAR(128),
  UNIQUE(document_id,locator,content_hash),
  FOREIGN KEY(document_id) REFERENCES knowledge_document(id)
);

-- 保存训练检查或负荷提醒规则的版本，规则依据指向具体知识片段。
CREATE TABLE rule (
  id VARCHAR(128) PRIMARY KEY NOT NULL,
  code VARCHAR(120) NOT NULL CHECK(code<>''),
  version BIGINT NOT NULL CHECK(version>0),
  purpose VARCHAR(128) NOT NULL CHECK(purpose IN ('plan_check','load_notice')),
  chunk_id VARCHAR(128) NOT NULL,
  definition_json LONGTEXT NOT NULL CHECK(json_valid(definition_json) AND json_type(definition_json)='OBJECT'),
  review_json LONGTEXT NOT NULL CHECK(json_valid(review_json) AND json_type(review_json)='OBJECT'),
  published_at VARCHAR(128),
  withdrawn_at VARCHAR(128),
  CHECK(withdrawn_at IS NULL OR published_at IS NOT NULL),
  UNIQUE(code,version),
  FOREIGN KEY(chunk_id) REFERENCES knowledge_chunk(id)
);

-- 保存任务状态、固定输入、处理中记录、执行权及结案结果。
CREATE TABLE job (
  id VARCHAR(128) PRIMARY KEY NOT NULL,
  profile_id BIGINT NOT NULL,
  kind VARCHAR(32) NOT NULL CHECK(kind IN ('chat','plan','revision','coros_sync')),
  state VARCHAR(128) NOT NULL CHECK(state IN ('queued','running','succeeded','failed','canceled')),
  lease_token VARCHAR(128),
  lease_until VARCHAR(128),
  cancel_requested BIGINT NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
  deadline_at VARCHAR(128) NOT NULL,
  input_json LONGTEXT NOT NULL CHECK(json_valid(input_json) AND json_type(input_json)='OBJECT'),
  checkpoint_json LONGTEXT CHECK(checkpoint_json IS NULL OR (json_valid(checkpoint_json) AND json_type(checkpoint_json)='OBJECT')),
  result_json LONGTEXT CHECK(result_json IS NULL OR (json_valid(result_json) AND json_type(result_json)='OBJECT')),
  finished_at VARCHAR(128),
  CHECK((state IN ('succeeded','failed','canceled'))=(finished_at IS NOT NULL)),
  CHECK((finished_at IS NOT NULL)=(result_json IS NOT NULL)),
  CHECK((state='running')=(lease_token IS NOT NULL AND lease_until IS NOT NULL)),
  CHECK((lease_token IS NULL)=(lease_until IS NULL)),
  FOREIGN KEY(profile_id) REFERENCES profile(id)
);

-- 保存一版课表的日期范围、依据、审核结果及生成任务。天数包含首尾两天。
CREATE TABLE plan_revision (
  id VARCHAR(128) PRIMARY KEY NOT NULL,
  goal_id VARCHAR(128) NOT NULL,
  goal_version BIGINT NOT NULL CHECK(goal_version>0),
  created_by_job_id VARCHAR(128) NOT NULL,
  version BIGINT NOT NULL CHECK(version>0),
  base_revision_id VARCHAR(128),
  start_date DATE NOT NULL,
  end_date DATE NOT NULL,
  duration_days BIGINT GENERATED ALWAYS AS (
    DATEDIFF(end_date,start_date)+1
  ) VIRTUAL,
  safety_epoch BIGINT NOT NULL,
  content_hash VARCHAR(96) NOT NULL CHECK(content_hash<>''),
  snapshot_json LONGTEXT NOT NULL CHECK(json_valid(snapshot_json) AND json_type(snapshot_json)='OBJECT'
    AND COALESCE(json_type(json_extract(snapshot_json,'$.rule_version_ids'))='ARRAY',0)),
  result_json LONGTEXT NOT NULL CHECK(json_valid(result_json) AND json_type(result_json)='OBJECT'),
  review_json LONGTEXT,
  CHECK(review_json IS NULL OR (
    json_valid(review_json) AND json_type(review_json)='OBJECT'
    AND json_unquote(json_extract(review_json,'$.content_hash')) <=> content_hash
    AND COALESCE(json_extract(review_json,'$.hard_result') IN ('pass','fail','unknown'),0)
    AND COALESCE(json_extract(review_json,'$.semantic_result') IN ('pass','partial','fail','unavailable'),0)
  )),
  CHECK(duration_days IS NOT NULL AND duration_days>0),
  UNIQUE(goal_id,version),
  UNIQUE(goal_id,id),
  CHECK(base_revision_id IS NULL OR base_revision_id<>id),
  FOREIGN KEY(goal_id,base_revision_id) REFERENCES plan_revision(goal_id,id),
  FOREIGN KEY(goal_id) REFERENCES race_goal(id),
  FOREIGN KEY(created_by_job_id) REFERENCES job(id)
);

-- 保存当前课表因某条负荷规则产生的提醒，同一输入只保存一次。
CREATE TABLE load_review (
  id VARCHAR(128) PRIMARY KEY NOT NULL,
  revision_id VARCHAR(128) NOT NULL,
  rule_id VARCHAR(128) NOT NULL,
  window_start DATE NOT NULL,
  window_end DATE NOT NULL,
  input_hash VARCHAR(128) NOT NULL CHECK(input_hash<>''),
  created_at VARCHAR(128) NOT NULL,
  dismissed_at VARCHAR(128),
  detail_json LONGTEXT NOT NULL CHECK(json_valid(detail_json) AND json_type(detail_json)='OBJECT'),
  CHECK(window_end>=window_start),
  UNIQUE(revision_id,rule_id,window_start,window_end,input_hash),
  FOREIGN KEY(revision_id) REFERENCES plan_revision(id),
  FOREIGN KEY(rule_id) REFERENCES rule(id)
);

-- 保存课表中的一课。同版中用当天日期和顺序号定位课次。
CREATE TABLE planned_session (
  revision_id VARCHAR(128) NOT NULL,
  session_key VARCHAR(128) NOT NULL,
  local_date DATE NOT NULL,
  seq_in_day BIGINT NOT NULL CHECK(seq_in_day>0),
  starts_at VARCHAR(128) NOT NULL,
  duration_ms BIGINT NOT NULL CHECK(duration_ms>0),
  data_json LONGTEXT NOT NULL CHECK(json_valid(data_json) AND json_type(data_json)='OBJECT'),
  PRIMARY KEY(revision_id,session_key),
  UNIQUE(revision_id,local_date,seq_in_day),
  FOREIGN KEY(revision_id) REFERENCES plan_revision(id) ON DELETE CASCADE
);

-- 将计划课关联实际活动，并固定核对当时所用的来源和补录版本。
CREATE TABLE session_execution (
  revision_id VARCHAR(128) NOT NULL,
  session_key VARCHAR(128) NOT NULL,
  activity_id VARCHAR(128) NOT NULL,
  activity_version BIGINT NOT NULL,
  supplement_version BIGINT,
  PRIMARY KEY(revision_id,session_key,activity_id),
  UNIQUE(revision_id,activity_id),
  FOREIGN KEY(revision_id,session_key) REFERENCES planned_session(revision_id,session_key),
  FOREIGN KEY(activity_id,activity_version) REFERENCES activity_revision(activity_id,version),
  FOREIGN KEY(activity_id,supplement_version) REFERENCES activity_revision(activity_id,version),
  FOREIGN KEY(activity_id) REFERENCES activity(id)
);

-- 按操作范围与提交编号保存请求指纹和结果，使重发能找回原操作。
CREATE TABLE operation (
  scope VARCHAR(300) NOT NULL,
  operation_key VARCHAR(250) NOT NULL,
  profile_id BIGINT NOT NULL,
  request_id VARCHAR(128) NOT NULL,
  action VARCHAR(128) NOT NULL CHECK(action<>''),
  resource_id VARCHAR(128),
  request_hash VARCHAR(128) NOT NULL,
  created_at VARCHAR(128) NOT NULL,
  job_id VARCHAR(128),
  result_json LONGTEXT NOT NULL CHECK(json_valid(result_json) AND json_type(result_json)='OBJECT'),
  PRIMARY KEY(scope,operation_key),
  FOREIGN KEY(profile_id) REFERENCES profile(id),
  FOREIGN KEY(job_id) REFERENCES job(id)
);

-- 每份档案当前绑定一条高驰连接。只保存 Windows 凭据的引用。
CREATE TABLE coros_connection (
  profile_id BIGINT PRIMARY KEY,
  account_ref VARCHAR(220) NOT NULL UNIQUE CHECK(account_ref<>''),
  credential_ref VARCHAR(300) NOT NULL UNIQUE CHECK(credential_ref<>''),
  connected_at VARCHAR(128) NOT NULL,
  FOREIGN KEY(profile_id) REFERENCES profile(id)
);

-- 按高驰连接和数据类别保存完成时间和续跑位置。旧连接替换时清理其书签。
CREATE TABLE sync_state (
  account_ref VARCHAR(220) NOT NULL,
  stream VARCHAR(32) NOT NULL,
  last_complete_at VARCHAR(128),
  run_end_at VARCHAR(128),
  query_checkpoint LONGTEXT CHECK(query_checkpoint IS NULL OR (json_valid(query_checkpoint) AND json_type(query_checkpoint)='OBJECT')),
  PRIMARY KEY(account_ref,stream),
  FOREIGN KEY(account_ref) REFERENCES coros_connection(account_ref) ON DELETE CASCADE
);

-- 单独保存每次同步取得的体能或近期负荷，保留采集时间和内容指纹。
CREATE TABLE coros_fitness_snapshot (
  insert_seq BIGINT UNSIGNED NOT NULL AUTO_INCREMENT UNIQUE INVISIBLE,
  id VARCHAR(128) PRIMARY KEY NOT NULL,
  profile_id BIGINT NOT NULL,
  account_ref VARCHAR(220) NOT NULL CHECK(account_ref<>''),
  stream VARCHAR(32) NOT NULL CHECK(stream IN ('fitness','training_load')),
  fetched_at VARCHAR(128) NOT NULL,
  observed_at VARCHAR(128),
  content_hash VARCHAR(96) NOT NULL CHECK(content_hash<>''),
  data_json LONGTEXT NOT NULL CHECK(json_valid(data_json) AND json_type(data_json)='OBJECT'),
  UNIQUE(profile_id,account_ref,stream,fetched_at,content_hash),
  FOREIGN KEY(profile_id) REFERENCES profile(id)
);

-- 当前生效的归课关系。旧关系与逐趟确认保存在训练的历史版本中。
CREATE TABLE training_activity (
  source_activity_id VARCHAR(128) PRIMARY KEY NOT NULL,
  source_version BIGINT NOT NULL,
  training_id VARCHAR(128) NOT NULL,
  position BIGINT NOT NULL CHECK(position>=0),
  CHECK(source_activity_id<>training_id),
  UNIQUE(training_id,position),
  FOREIGN KEY(source_activity_id,source_version) REFERENCES activity_revision(activity_id,version),
  FOREIGN KEY(source_activity_id) REFERENCES activity(id),
  FOREIGN KEY(training_id) REFERENCES activity(id)
);

-- 课表和备赛目标互相引用，等两张表都存在后再建立反向外键。
ALTER TABLE race_goal ADD FOREIGN KEY(id,active_revision_id) REFERENCES plan_revision(goal_id,id);

-- 保留规范化文本。ngram 负责缩小中文候选范围，应用层复核字面匹配与相关性。
CREATE TABLE knowledge_fts (
  chunk_id VARCHAR(128) PRIMARY KEY,
  terms TEXT NOT NULL,
  FOREIGN KEY(chunk_id) REFERENCES knowledge_chunk(id),
  FULLTEXT INDEX ix_terms (terms) WITH PARSER ngram
);

-- 按当地日期范围查活动时，索引可定位相关活动及其版本。
CREATE INDEX ix_activity_date ON activity_revision(local_date,activity_id,version);

-- 索引合并目标，方便核对仍指向同一堂活动的记录。
CREATE INDEX ix_activity_merged ON activity(merged_into_activity_id);

-- 来源数据直接列入。手工或补录版本须有关联的已确认草稿。
CREATE VIEW confirmed_activity_revision AS
  SELECT r.* FROM activity_revision r
  WHERE r.kind='source' OR EXISTS (
    SELECT 1 FROM intake_draft d
    WHERE d.activity_id=r.activity_id AND d.confirmed_revision=r.version AND d.state='confirmed'
  );

-- 只有仍生效的版本参与唯一性检查，历史版本在此索引中取 NULL。
CREATE UNIQUE INDEX uq_rule_current ON rule ((CASE WHEN published_at IS NOT NULL AND withdrawn_at IS NULL THEN code END));

-- 规则、引用片段与原始资料都有效时，规则才可参与业务判断。
CREATE VIEW available_rule AS
  SELECT r.* FROM rule r
  JOIN knowledge_chunk c ON c.id=r.chunk_id
  JOIN knowledge_document d ON d.id=c.document_id
  WHERE r.published_at IS NOT NULL AND r.withdrawn_at IS NULL
    AND c.withdrawn_at IS NULL AND d.withdrawn_at IS NULL;

-- 支持按状态、执行权期限和任务截止时间查找可处理任务。
CREATE INDEX ix_job_queue ON job(state,lease_until,deadline_at,id);

-- 按档案和操作时间查找本机办理过的操作。
CREATE INDEX ix_operation_profile_time ON operation(profile_id,created_at);

-- 便于按档案、账号及数据类别查询最近一次采集结果。
CREATE INDEX ix_coros_fitness_latest
  ON coros_fitness_snapshot(profile_id,account_ref,stream,fetched_at DESC,id DESC);

-- 按生成任务查询它产生的整版课表。
CREATE INDEX ix_revision_job ON plan_revision(created_by_job_id);

-- 按原文片段定位依赖它的规则。
CREATE INDEX ix_rule_chunk ON rule(chunk_id);

-- 按规则查曾经触发的负荷复核。
CREATE INDEX ix_load_review_rule ON load_review(rule_id);

DELIMITER $$
-- 高驰活动只接受来源或补录版本。补录引用的版本必须是该堂活动的高驰来源。
CREATE TRIGGER activity_revision_source_matches
BEFORE INSERT ON activity_revision
FOR EACH ROW
BEGIN
  IF EXISTS (
  SELECT 1 FROM activity a WHERE a.id=NEW.activity_id
    AND (a.source='coros')<>(NEW.kind IN ('source','supplement'))
) OR (NEW.kind='supplement' AND NOT EXISTS (
  SELECT 1 FROM activity_revision r WHERE r.activity_id=NEW.activity_id
    AND r.version=NEW.base_version AND r.kind='source'
)) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid_activity_revision_source';
  END IF;
END$$

-- 所有草稿先按待处理创建，确认时再关联正式记录。
CREATE TRIGGER draft_starts_open BEFORE INSERT ON intake_draft
FOR EACH ROW
BEGIN
  IF NEW.state<>'open' THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='draft_must_start_open';
  END IF;
END$$

-- 更新仅接受尚未处理的草稿，版本递增。确认时验证活动属于同一档案。
CREATE TRIGGER draft_confirmation BEFORE UPDATE ON intake_draft
FOR EACH ROW
BEGIN
  IF OLD.state<>'open' OR NEW.id<>OLD.id OR NEW.profile_id<>OLD.profile_id
  OR NEW.version<>OLD.version+1
  OR (NEW.state='confirmed' AND NOT EXISTS (
    SELECT 1 FROM activity_revision r JOIN activity a ON a.id=r.activity_id
    WHERE a.profile_id=NEW.profile_id AND r.activity_id=NEW.activity_id
      AND r.version=NEW.confirmed_revision AND r.kind IN ('manual','supplement')
  )) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid_draft_update';
  END IF;
END$$

-- 已发布规则的内容固定。撤回后保留撤回时间以便审查。
CREATE TRIGGER published_rule_immutable BEFORE UPDATE ON rule
FOR EACH ROW
BEGIN
  IF OLD.published_at IS NOT NULL AND (
  NOT (NEW.id <=> OLD.id) OR NOT (NEW.code <=> OLD.code) OR NOT (NEW.version <=> OLD.version)
  OR NOT (NEW.purpose <=> OLD.purpose) OR NOT (NEW.chunk_id <=> OLD.chunk_id)
  OR NOT (NEW.definition_json <=> OLD.definition_json) OR NOT (NEW.review_json <=> OLD.review_json)
  OR NOT (NEW.published_at <=> OLD.published_at)
  OR (OLD.withdrawn_at IS NOT NULL AND NOT (NEW.withdrawn_at <=> OLD.withdrawn_at))
) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='published_rule_is_immutable';
  END IF;
END$$

-- 实际执行只接受可用的来源或已确认记录，并检查补录对应的来源版本。
CREATE TRIGGER execution_uses_confirmed_records BEFORE INSERT ON session_execution
FOR EACH ROW
BEGIN
  IF NOT EXISTS (
  SELECT 1 FROM confirmed_activity_revision r
  WHERE r.activity_id=NEW.activity_id AND r.version=NEW.activity_version
    AND r.kind IN ('source','manual')
) OR (NEW.supplement_version IS NOT NULL AND NOT EXISTS (
  SELECT 1 FROM confirmed_activity_revision r
  JOIN activity_revision a ON a.activity_id=r.activity_id AND a.version=NEW.activity_version
  WHERE r.activity_id=NEW.activity_id AND r.version=NEW.supplement_version
    AND r.kind='supplement' AND a.kind='source' AND r.base_version<=a.version
)) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='execution_requires_confirmed_activity';
  END IF;
END$$

-- 既有核对关系固定。需要纠正关联时由业务流程替换整条记录。
CREATE TRIGGER execution_stays_linked BEFORE UPDATE ON session_execution
FOR EACH ROW
BEGIN
  SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='replace_execution_link_instead_of_editing_it';
END$$

-- 先建立备赛安排，后续才允许启用一版满足条件的课表。
CREATE TRIGGER race_goal_starts_without_plan
BEFORE INSERT ON race_goal
FOR EACH ROW
BEGIN
  IF NEW.active_revision_id IS NOT NULL THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='new_goal_must_start_without_active_plan';
  END IF;
END$$

-- 版本每次递增一位，以便发现源赛程在排课或确认期间发生变化。
CREATE TRIGGER race_goal_version_increases
BEFORE UPDATE ON race_goal
FOR EACH ROW
BEGIN
  IF NEW.version<>OLD.version AND NEW.version<>OLD.version+1 THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid_race_goal_version';
  END IF;
END$$

-- 更换主项后推高备赛版本，使旧版本生成的课表失去当前版本资格。
CREATE TRIGGER race_goal_primary_changed
BEFORE UPDATE ON race_goal
FOR EACH ROW
BEGIN
  IF NEW.primary_event_m<>OLD.primary_event_m THEN
    SET NEW.version=OLD.version+1;
  END IF;
END$$

-- 具体比赛的编号及归属固定，避免转移后绕过原备赛安排的版本检查。
CREATE TRIGGER race_entry_stays_with_goal
BEFORE UPDATE ON race_entry
FOR EACH ROW
BEGIN
  IF NEW.id<>OLD.id OR NEW.goal_id<>OLD.goal_id THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='race_entry_identity_cannot_change';
  END IF;
END$$

-- 增加比赛会改变排课依据，因此提升该备赛安排的版本。
CREATE TRIGGER race_entry_added AFTER INSERT ON race_entry
FOR EACH ROW
BEGIN
  UPDATE race_goal SET version=version+1 WHERE id=NEW.goal_id;
END$$

-- 只有影响赛事安排或目标成绩的字段变化时，才更新备赛版本。
CREATE TRIGGER race_entry_changed AFTER UPDATE ON race_entry
FOR EACH ROW
BEGIN
  IF NOT (NEW.event_m <=> OLD.event_m) OR NOT (NEW.stage <=> OLD.stage)
  OR NOT (NEW.local_date <=> OLD.local_date) OR NOT (NEW.local_start_time <=> OLD.local_start_time)
  OR NOT (NEW.seq_in_day <=> OLD.seq_in_day) OR NOT (NEW.status <=> OLD.status)
  OR NOT (NEW.target_time_ms <=> OLD.target_time_ms) THEN
    UPDATE race_goal SET version=version+1 WHERE id=NEW.goal_id;
  END IF;
END$$

-- 删除一场比赛后，更新备赛版本，使旧课表能被识别。
CREATE TRIGGER race_entry_removed AFTER DELETE ON race_entry
FOR EACH ROW
BEGIN
  UPDATE race_goal SET version=version+1 WHERE id=OLD.goal_id;
END$$

-- 启用时再次核对备赛版本、已完成的任务、课次、审核、安全状态和规则有效性。
CREATE TRIGGER plan_active_requires_review
BEFORE UPDATE ON race_goal
FOR EACH ROW
BEGIN
  IF NEW.active_revision_id IS NOT NULL AND NOT (NEW.active_revision_id <=> OLD.active_revision_id) AND NOT EXISTS (
    SELECT 1 FROM plan_revision r
    JOIN job j ON j.id=r.created_by_job_id
    JOIN profile p ON p.id=NEW.profile_id
    WHERE r.id=NEW.active_revision_id AND r.goal_id=NEW.id AND r.goal_version=NEW.version
      AND NEW.primary_event_m=OLD.primary_event_m AND NEW.version=OLD.version
      AND json_extract(r.review_json,'$.hard_result')='pass'
      AND json_extract(r.review_json,'$.semantic_result') IN ('pass','partial')
      AND CAST(JSON_UNQUOTE(JSON_EXTRACT(r.review_json,'$.content_hash')) AS BINARY)=CAST(r.content_hash AS BINARY)
      AND EXISTS (SELECT 1 FROM planned_session s WHERE s.revision_id=r.id)
      AND j.state='succeeded' AND j.profile_id=NEW.profile_id
      AND p.safety_state='clear' AND p.safety_epoch=r.safety_epoch
      AND NOT EXISTS (
        SELECT 1 FROM JSON_TABLE(r.snapshot_json,'$.rule_version_ids[*]' COLUMNS (rule_id VARCHAR(128) PATH '$', raw_id JSON PATH '$')) v
        WHERE NOT (JSON_TYPE(v.raw_id) <=> 'STRING') OR NOT EXISTS (
          SELECT 1 FROM available_rule a WHERE a.id=v.rule_id AND a.purpose='plan_check'
        )
      )
  ) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='plan_version_not_ready';
  END IF;
END$$

-- 提醒只能基于当前启用的课表，且规则仍有效并专用于负荷提醒。
CREATE TRIGGER load_review_requires_current_plan_and_rule
BEFORE INSERT ON load_review
FOR EACH ROW
BEGIN
  IF NOT EXISTS (
  SELECT 1 FROM plan_revision p JOIN race_goal g ON g.id=p.goal_id
  WHERE p.id=NEW.revision_id AND g.active_revision_id=p.id AND p.goal_version=g.version
) OR NOT EXISTS (
  SELECT 1 FROM available_rule r WHERE r.id=NEW.rule_id AND r.purpose='load_notice'
) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='load_review_requires_current_plan_and_rule';
  END IF;
END$$

-- 课次日期须在本版课表内，已有审核结果后停止添加。
CREATE TRIGGER plan_session_in_revision
BEFORE INSERT ON planned_session
FOR EACH ROW
BEGIN
  IF NOT EXISTS (
  SELECT 1 FROM plan_revision r
  WHERE r.id=NEW.revision_id AND NEW.local_date BETWEEN r.start_date AND r.end_date
) OR EXISTS (
  SELECT 1 FROM plan_revision r WHERE r.id=NEW.revision_id AND r.review_json IS NOT NULL
) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='plan_session_out_of_range_or_finalized';
  END IF;
END$$

-- 生成课表时须匹配当前备赛版本、同档案的任务、主项和最后一场比赛日期。
CREATE TRIGGER plan_revision_matches_race_goal
BEFORE INSERT ON plan_revision
FOR EACH ROW
BEGIN
  IF NOT EXISTS (
  SELECT 1 FROM race_goal g JOIN job j ON j.id=NEW.created_by_job_id
  WHERE g.id=NEW.goal_id AND g.version=NEW.goal_version AND j.profile_id=g.profile_id
    AND j.kind IN ('plan','revision')
    AND EXISTS (
      SELECT 1 FROM race_entry e
      WHERE e.goal_id=g.id AND e.event_m=g.primary_event_m AND e.status<>'withdrawn'
    )
    AND NEW.end_date=(
      SELECT MAX(local_date) FROM race_entry e WHERE e.goal_id=g.id AND e.status<>'withdrawn'
    )
) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='revision_must_match_current_competitions';
  END IF;
END$$

-- 先保存待审核的方案，课次齐备后可以提交审核。
CREATE TRIGGER plan_revision_starts_unreviewed
BEFORE INSERT ON plan_revision
FOR EACH ROW
BEGIN
  IF NEW.review_json IS NOT NULL THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='plan_version_must_start_unreviewed';
  END IF;
END$$

-- 一版课表的日期、依据和结果固定，内容变更应保存成新版本。
CREATE TRIGGER plan_revision_immutable
BEFORE UPDATE ON plan_revision
FOR EACH ROW
BEGIN
  IF NOT (NEW.id <=> OLD.id) OR
     NOT (NEW.goal_id <=> OLD.goal_id) OR
     NOT (NEW.goal_version <=> OLD.goal_version) OR
     NOT (NEW.created_by_job_id <=> OLD.created_by_job_id) OR
     NOT (NEW.version <=> OLD.version) OR
     NOT (NEW.base_revision_id <=> OLD.base_revision_id) OR
     NOT (NEW.start_date <=> OLD.start_date) OR
     NOT (NEW.end_date <=> OLD.end_date) OR
     NOT (NEW.safety_epoch <=> OLD.safety_epoch) OR
     NOT (NEW.content_hash <=> OLD.content_hash) OR
     NOT (NEW.snapshot_json <=> OLD.snapshot_json) OR
     NOT (NEW.result_json <=> OLD.result_json) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='immutable_plan_revision';
  END IF;
END$$

-- 审核结论只写一次。标记通过时，确认本版至少已有一堂课。
CREATE TRIGGER plan_revision_review_once
BEFORE UPDATE ON plan_revision
FOR EACH ROW
BEGIN
  IF OLD.review_json IS NOT NULL OR NEW.review_json IS NULL
  OR (json_extract(NEW.review_json,'$.hard_result')='pass' AND NOT EXISTS (
    SELECT 1 FROM planned_session WHERE revision_id=NEW.id
  )) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='plan_review_already_sealed_or_missing_sessions';
  END IF;
END$$

-- 每堂计划课的已存内容固定，变更通过新版本表达。
CREATE TRIGGER plan_session_immutable
BEFORE UPDATE ON planned_session
FOR EACH ROW
BEGIN
  SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='immutable_plan_session';
END$$

-- 审核完成后冻结课次集合，便于复核当时通过的是哪一整版。
CREATE TRIGGER sealed_plan_session_no_delete
BEFORE DELETE ON planned_session
FOR EACH ROW
BEGIN
  IF EXISTS (
  SELECT 1 FROM plan_revision r WHERE r.id=OLD.revision_id AND r.review_json IS NOT NULL
) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='cannot_delete_session_from_sealed_plan';
  END IF;
END$$

-- 已写入的活动版本保留原样。高驰内容变化时新增一个版本。
CREATE TRIGGER activity_revision_immutable
BEFORE UPDATE ON activity_revision
FOR EACH ROW
BEGIN
  SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='immutable_activity_revision';
END$$

-- 仅可关联同一档案、同一账号的高驰来源。补录版本不能冒充设备来源。
CREATE TRIGGER training_activity_matches_source BEFORE INSERT ON training_activity
FOR EACH ROW
BEGIN
  IF NOT EXISTS (
  SELECT 1 FROM activity a JOIN activity t ON t.id=NEW.training_id
  JOIN activity_revision r ON r.activity_id=a.id AND r.version=NEW.source_version
  WHERE a.id=NEW.source_activity_id AND a.profile_id=t.profile_id AND a.account_ref=t.account_ref
    AND a.source='coros' AND a.merged_into_activity_id IS NULL AND t.source='combined' AND r.kind='source'
) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid_training_activity_source';
  END IF;
END$$
DELIMITER ;
