CREATE TABLE a (id int PRIMARY KEY);
CREATE TABLE b (
  a_id int UNIQUE, -- guess
  b_id int,
  category_id int
);
CREATE TABLE categories (id int, b_id int);
