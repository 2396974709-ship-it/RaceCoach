-- v6 由 database.py 分阶段执行。MySQL 的结构变更不会随应用事务回滚。
-- 先解除旧的单目标限制，保留其字段，直到所有旧计划都已建立关联。
DROP TRIGGER IF EXISTS race_goal_starts_without_plan;
DROP TRIGGER IF EXISTS plan_active_requires_review;
DROP TRIGGER IF EXISTS load_review_requires_current_plan_and_rule;
DROP TRIGGER IF EXISTS plan_revision_matches_race_goal;
DROP TRIGGER IF EXISTS plan_revision_immutable;
DROP TRIGGER IF EXISTS plan_revision_review_once;

-- expand
ALTER TABLE race_goal DROP FOREIGN KEY race_goal_ibfk_2, DROP INDEX id,
  ADD UNIQUE KEY uq_goal_owner(profile_id,id);
ALTER TABLE plan_revision
  DROP FOREIGN KEY plan_revision_ibfk_1, DROP FOREIGN KEY plan_revision_ibfk_2,
  DROP INDEX goal_id,
  ADD profile_id BIGINT NULL;
ALTER TABLE profile ADD active_plan_revision_id VARCHAR(128) NULL;

-- 先建立唯一关联，历史版本号仅供核对旧记录。每个版本最多有一个重点目标。
CREATE TABLE plan_revision_goal (
  revision_id VARCHAR(128) NOT NULL,
  profile_id BIGINT NOT NULL,
  goal_id VARCHAR(128) NOT NULL,
  goal_version BIGINT NOT NULL CHECK(goal_version>0),
  is_focus BOOLEAN NOT NULL CHECK(is_focus IN (0,1)),
  legacy_version BIGINT NULL,
  focus_revision VARCHAR(128) GENERATED ALWAYS AS (IF(is_focus,revision_id,NULL)) VIRTUAL,
  PRIMARY KEY(revision_id,goal_id),
  UNIQUE KEY uq_focus(focus_revision),
  KEY ix_goal_history(goal_id,goal_version),
  FOREIGN KEY(profile_id,goal_id) REFERENCES race_goal(profile_id,id)
) COMMENT='RaceCoach v6 plan_revision_goal';

-- backfill
-- 旧版本号按目标分配。不同目标出现相同版本时，只给重复的编号重新分配，保留所有主键。
INSERT INTO plan_revision_goal(revision_id,profile_id,goal_id,goal_version,is_focus,legacy_version)
  SELECT r.id,g.profile_id,g.id,r.goal_version,1,r.version
  FROM plan_revision r JOIN race_goal g ON g.id=r.goal_id;
UPDATE plan_revision r JOIN (
  SELECT id,profile_id,legacy_version,
    ROW_NUMBER() OVER (PARTITION BY profile_id,legacy_version ORDER BY id) AS occurrence,
    MAX(legacy_version) OVER (PARTITION BY profile_id) AS highest,
    ROW_NUMBER() OVER (PARTITION BY profile_id ORDER BY legacy_version,id) AS seq
  FROM (SELECT revision_id AS id,profile_id,legacy_version FROM plan_revision_goal) original
) old ON old.id=r.id
  SET r.profile_id=old.profile_id,r.version=IF(old.occurrence=1,old.legacy_version,old.highest+old.seq);
UPDATE profile p JOIN race_goal g ON g.profile_id=p.id AND g.active_revision_id IS NOT NULL
  SET p.active_plan_revision_id=g.active_revision_id;

-- contract
-- 原有计划和课次编号不变。组合外键禁止跨档案引用，历史目标版本不绑定当前版本。
ALTER TABLE plan_revision
  DROP INDEX goal_id_2, DROP INDEX goal_id_3, DROP COLUMN goal_version, DROP COLUMN goal_id,
  MODIFY profile_id BIGINT NOT NULL,
  ADD UNIQUE KEY uq_plan_owner(profile_id,id),
  ADD UNIQUE KEY uq_plan_version(profile_id,version),
  ADD FOREIGN KEY(profile_id) REFERENCES profile(id);
ALTER TABLE plan_revision ADD CONSTRAINT fk_previous_version FOREIGN KEY(profile_id,base_revision_id) REFERENCES plan_revision(profile_id,id);
ALTER TABLE plan_revision_goal ADD CONSTRAINT fk_plan_link
  FOREIGN KEY(profile_id,revision_id) REFERENCES plan_revision(profile_id,id);
ALTER TABLE profile ADD CONSTRAINT fk_current_plan
  FOREIGN KEY(id,active_plan_revision_id) REFERENCES plan_revision(profile_id,id);
ALTER TABLE race_goal DROP COLUMN active_revision_id;

-- guards
-- 聚合所有目标。任一目标改期、退出全部场次、主项丢失或没有重点时，整版需重新核对。
CREATE VIEW valid_plan_goals AS
  SELECT link.revision_id, MAX(e.local_date) AS last_date
  FROM plan_revision_goal link JOIN race_goal g ON g.id=link.goal_id
  LEFT JOIN race_entry e ON e.goal_id=g.id AND e.status<>'withdrawn'
  GROUP BY link.revision_id
  HAVING MAX(link.is_focus)=1 AND MIN(link.goal_version=g.version)=1
    AND COUNT(DISTINCT IF(e.event_m=g.primary_event_m,g.id,NULL))=COUNT(DISTINCT g.id);

DELIMITER $$
-- 新档案不得预先指定正在执行的课表。
CREATE TRIGGER profile_starts_without_plan BEFORE INSERT ON profile
FOR EACH ROW
BEGIN
  IF NEW.active_plan_revision_id IS NOT NULL THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='new_profile_must_start_without_active_plan';
  END IF;
END$$

-- 此时关联行还未写入，先核对任务归属。完整赛程在复核和启用时检查。
CREATE TRIGGER plan_revision_matches_job BEFORE INSERT ON plan_revision
FOR EACH ROW
BEGIN
  IF NOT EXISTS (SELECT 1 FROM job WHERE id=NEW.created_by_job_id
      AND profile_id=NEW.profile_id AND kind IN ('plan','revision')) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid_plan_job';
  END IF;
END$$

-- 增加目标时锁定所属计划，避免与提交审核并发。旧版的版本映射由迁移专用。
CREATE TRIGGER plan_goal_open BEFORE INSERT ON plan_revision_goal
FOR EACH ROW
BEGIN
  IF NEW.legacy_version IS NOT NULL OR NOT EXISTS (
    SELECT 1 FROM plan_revision r JOIN race_goal g ON g.profile_id=r.profile_id
    WHERE r.id=NEW.revision_id AND r.profile_id=NEW.profile_id AND r.review_json IS NULL
      AND g.id=NEW.goal_id AND g.version=NEW.goal_version FOR UPDATE
  ) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid_or_closed_plan_goal';
  END IF;
END$$

-- 每版关联是固定输入，改动需保存新版本。未提交的写入可整笔回滚。
CREATE TRIGGER plan_goal_immutable BEFORE UPDATE ON plan_revision_goal
FOR EACH ROW
BEGIN
  SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='immutable_plan_goal';
END$$
CREATE TRIGGER plan_goal_preserve BEFORE DELETE ON plan_revision_goal
FOR EACH ROW
BEGIN
  SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='immutable_plan_goal';
END$$

-- 只允许一次审核写入，禁止改变已生成的内容及所属运动员。
CREATE TRIGGER plan_revision_immutable BEFORE UPDATE ON plan_revision
FOR EACH ROW
BEGIN
  IF NEW.id<>OLD.id OR NEW.profile_id<>OLD.profile_id OR NEW.created_by_job_id<>OLD.created_by_job_id
    OR NEW.version<>OLD.version OR NOT (NEW.base_revision_id <=> OLD.base_revision_id)
    OR NEW.start_date<>OLD.start_date OR NEW.end_date<>OLD.end_date OR NEW.safety_epoch<>OLD.safety_epoch
    OR NEW.content_hash<>OLD.content_hash OR NEW.snapshot_json<>OLD.snapshot_json OR NEW.result_json<>OLD.result_json THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='immutable_plan_revision';
  END IF;
END$$

CREATE TRIGGER plan_revision_review_once BEFORE UPDATE ON plan_revision
FOR EACH ROW
BEGIN
  IF OLD.review_json IS NOT NULL OR NEW.review_json IS NULL
    OR NOT EXISTS (SELECT 1 FROM valid_plan_goals WHERE revision_id=NEW.id AND last_date=NEW.end_date)
    OR (JSON_EXTRACT(NEW.review_json,'$.hard_result')='pass' AND NOT EXISTS (
      SELECT 1 FROM planned_session WHERE revision_id=NEW.id
    )) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid_plan_review_or_goals';
  END IF;
END$$

-- 切换唯一生效版本前，重新核对每个比赛目标、审核、任务、安全状态和规则。
CREATE TRIGGER plan_active_requires_review BEFORE UPDATE ON profile
FOR EACH ROW
BEGIN
  IF NEW.active_plan_revision_id IS NOT NULL AND NOT (NEW.active_plan_revision_id <=> OLD.active_plan_revision_id)
    AND NOT EXISTS (
      SELECT 1 FROM plan_revision r
      JOIN job j ON j.id=r.created_by_job_id
      JOIN valid_plan_goals v ON v.revision_id=r.id AND v.last_date=r.end_date
      WHERE r.id=NEW.active_plan_revision_id AND r.profile_id=NEW.id
        AND JSON_EXTRACT(r.review_json,'$.hard_result')='pass'
        AND JSON_EXTRACT(r.review_json,'$.semantic_result') IN ('pass','partial')
        AND CAST(JSON_UNQUOTE(JSON_EXTRACT(r.review_json,'$.content_hash')) AS BINARY)=CAST(r.content_hash AS BINARY)
        AND EXISTS (SELECT 1 FROM planned_session s WHERE s.revision_id=r.id)
        AND j.state='succeeded' AND j.profile_id=NEW.id
        AND NEW.safety_state='clear' AND NEW.safety_epoch=r.safety_epoch
        AND NOT EXISTS (
          SELECT 1 FROM JSON_TABLE(r.snapshot_json,'$.rule_version_ids[*]' COLUMNS (rule_id VARCHAR(128) PATH '$', raw_id JSON PATH '$')) v_rule
          WHERE NOT (JSON_TYPE(v_rule.raw_id) <=> 'STRING') OR NOT EXISTS (
            SELECT 1 FROM available_rule a WHERE a.id=v_rule.rule_id AND a.purpose='plan_check'
          )
        )
    ) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='plan_version_not_ready';
  END IF;
END$$

-- 保留旧负荷复核的限制，比赛变动后不允许继续套用过期版本。
CREATE TRIGGER load_review_requires_current_plan_and_rule BEFORE INSERT ON load_review
FOR EACH ROW
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM profile p JOIN valid_plan_goals v ON v.revision_id=p.active_plan_revision_id
    WHERE v.revision_id=NEW.revision_id
  ) OR NOT EXISTS (
    SELECT 1 FROM available_rule r WHERE r.id=NEW.rule_id AND r.purpose='load_notice'
  ) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='load_review_requires_current_plan_and_rule';
  END IF;
END$$
DELIMITER ;
