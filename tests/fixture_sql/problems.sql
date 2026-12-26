CREATE TABLE users (id int PRIMARY KEY, 2fa boolean, name text);
CREATE TABLE users (id int);
CREATE TABLE recent AS SELECT * FROM users;
CREATE TABLE copies (LIKE missing INCLUDING ALL, id int);
CREATE TABLE posts (
  id int PRIMARY KEY,
  user_id int REFERENCES users(id),
  topic_id int REFERENCES topics(id),
  PRIMARY KEY,
  UNIQUE (nope)
);
ALTER TABLE posts DROP COLUMN gone;
ALTER TABLE comments ADD COLUMN x int;
CREATE INDEX i ON comments (x);
SELECT 1;
CREATE TABLE 注文明細 (　id int NOT NULL,　数量 int　);
CREATE TABLE tail (id int PRIMARY KEY, post_id int
