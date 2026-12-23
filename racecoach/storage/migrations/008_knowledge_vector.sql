-- 同一模型下，标题与正文相同的片段共用一份向量。授权和版本始终从原文表核对。
CREATE TABLE knowledge_vector (
  input_hash CHAR(64) NOT NULL,
  model_key VARCHAR(128) NOT NULL,
  dimensions INT UNSIGNED NOT NULL,
  embedding BLOB NOT NULL,
  PRIMARY KEY (model_key, input_hash),
  CHECK (dimensions > 0 AND OCTET_LENGTH(embedding) = dimensions * 4)
);
