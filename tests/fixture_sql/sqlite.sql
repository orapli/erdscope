PRAGMA foreign_keys=OFF;
BEGIN TRANSACTION;
CREATE TABLE sqlite_sequence(name,seq);
CREATE TABLE IF NOT EXISTS "artists" (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE ON CONFLICT IGNORE);
CREATE TABLE albums(
  id INTEGER PRIMARY KEY,
  title,                      -- SQLite columns need no type
  "artist id" INTEGER NOT NULL REFERENCES artists(id) ON DELETE NO ACTION,
  released DATE DEFAULT (date('now')),
  price DECIMAL(10, 2) DEFAULT -1.5,
  UNIQUE (title, "artist id")
) WITHOUT ROWID;
CREATE TABLE "new_tracks" (album_id INT, no INT, title VARCHAR(80), foreign key(album_id) references Albums, PRIMARY KEY (album_id, no));
DROP TABLE IF EXISTS tracks;
ALTER TABLE "new_tracks" RENAME TO "tracks";
ALTER TABLE tracks RENAME COLUMN no TO position;
ALTER TABLE tracks ADD COLUMN seconds INTEGER NOT NULL DEFAULT 0;
ALTER TABLE tracks DROP COLUMN title;
CREATE VIRTUAL TABLE search USING fts5(title);
CREATE INDEX albums_expr ON albums (lower(title), price);
COMMIT;
