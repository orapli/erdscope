-- Shared provider-contract domain (test_provider_contract.py): users 1:N posts,
-- users 1:1 profiles, posts M:N tags through a join table, posts self-reference.
CREATE TABLE users (
  id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  name varchar(255) NOT NULL
);
CREATE TABLE profiles (
  id integer PRIMARY KEY,
  user_id integer NOT NULL UNIQUE REFERENCES users (id)
);
CREATE TABLE posts (
  id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  user_id integer NOT NULL REFERENCES users (id),
  parent_id integer REFERENCES posts (id),
  title varchar(255) NOT NULL
);
CREATE TABLE tags (id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY, name varchar(255) NOT NULL);
CREATE TABLE posts_tags (
  post_id integer REFERENCES posts (id),
  tag_id integer REFERENCES tags (id),
  PRIMARY KEY (post_id, tag_id)
);
