"""SQL for the manga site. Written for Postgres ($1, $2 ...); db.py rewrites it for SQLite."""

CARD = """m.id, m.title, m.title_english, m.cover, m.score, m.status, m.format, m.start_year,
          m.chapter_count, m.genres, m.last_chapter_at"""

ORDER = {
    "popularity": "m.popularity DESC, m.id",
    "score": "m.score DESC NULLS LAST, m.id",
    "title": "m.title, m.id",
    "updated": "m.last_chapter_at DESC, m.id",
    "newest": "m.start_year DESC NULLS LAST, m.id",
}

# $1 search text or NULL, $2 genre or NULL, $3 status or NULL, $4 limit, $5 offset
LIST_WHERE = """WHERE (CAST($1 AS TEXT) IS NULL OR m.search LIKE '%' || CAST($1 AS TEXT) || '%')
  AND (CAST($2 AS TEXT) IS NULL OR (',' || m.genres || ',') LIKE '%,' || CAST($2 AS TEXT) || ',%')
  AND (CAST($3 AS TEXT) IS NULL OR m.status = CAST($3 AS TEXT))"""


def list_sql(order: str) -> str:
    return f"SELECT {CARD} FROM manga m {LIST_WHERE} ORDER BY {ORDER[order]} LIMIT $4 OFFSET $5"


COUNT_SQL = f"SELECT count(*) AS n FROM manga m {LIST_WHERE}"

HOME_POPULAR = f"SELECT {CARD} FROM manga m ORDER BY m.popularity DESC, m.id LIMIT 12"
HOME_TOP = f"SELECT {CARD} FROM manga m ORDER BY m.score DESC NULLS LAST, m.id LIMIT 12"
HOME_UPDATED = f"SELECT {CARD} FROM manga m ORDER BY m.last_chapter_at DESC, m.id LIMIT 18"

GENRES = "SELECT name, count FROM genres ORDER BY count DESC, name"

MANGA = """SELECT m.id, m.title, m.title_english, m.title_native, m.description, m.status, m.format,
       m.start_year, m.end_year, m.score, m.popularity, m.volumes, m.chapter_count, m.authors,
       m.genres, m.cover, m.banner, m.last_chapter_at
FROM manga m WHERE m.id = $1"""

MANGA_EXISTS = "SELECT 1 FROM manga WHERE id = $1"

CHAPTERS = """SELECT id, number, title, pages, published_at FROM chapters
WHERE manga_id = $1 ORDER BY number DESC"""

CHAPTER = """SELECT c.id, c.manga_id, c.number, c.title, c.pages, c.published_at, m.title AS manga_title,
  (SELECT p.id FROM chapters p WHERE p.manga_id = c.manga_id AND p.number = c.number - 1) AS prev_id,
  (SELECT n.id FROM chapters n WHERE n.manga_id = c.manga_id AND n.number = c.number + 1) AS next_id
FROM chapters c JOIN manga m ON m.id = c.manga_id WHERE c.id = $1"""

FIRST_CHAPTER = "SELECT id FROM chapters WHERE manga_id = $1 AND number = 1"

# ---- users ------------------------------------------------------------------------------------
USER_BY_NAME = "SELECT id, username, password_hash FROM users WHERE username = $1"
INSERT_USER = "INSERT INTO users (username, password_hash, created_at) VALUES ($1, $2, $3) RETURNING id"
UPDATE_HASH = "UPDATE users SET password_hash = $2 WHERE id = $1"

BOOKMARKS = f"""SELECT {CARD}, b.created_at AS bookmarked_at FROM bookmarks b JOIN manga m ON m.id = b.manga_id
WHERE b.user_id = $1 ORDER BY b.created_at DESC LIMIT 200"""
ADD_BOOKMARK = """INSERT INTO bookmarks (user_id, manga_id, created_at) VALUES ($1, $2, $3)
ON CONFLICT (user_id, manga_id) DO NOTHING"""
DEL_BOOKMARK = "DELETE FROM bookmarks WHERE user_id = $1 AND manga_id = $2"
IS_BOOKMARKED = "SELECT 1 FROM bookmarks WHERE user_id = $1 AND manga_id = $2"

SAVE_PROGRESS = """INSERT INTO progress (user_id, manga_id, chapter_id, page, updated_at) VALUES ($1, $2, $3, $4, $5)
ON CONFLICT (user_id, manga_id) DO UPDATE SET chapter_id = excluded.chapter_id, page = excluded.page,
  updated_at = excluded.updated_at"""
PROGRESS_FOR = """SELECT p.chapter_id, p.page, c.number FROM progress p JOIN chapters c ON c.id = p.chapter_id
WHERE p.user_id = $1 AND p.manga_id = $2"""
HISTORY = f"""SELECT {CARD}, p.chapter_id, p.page, c.number AS chapter_number, c.pages AS chapter_pages,
  p.updated_at AS read_at
FROM progress p JOIN manga m ON m.id = p.manga_id JOIN chapters c ON c.id = p.chapter_id
WHERE p.user_id = $1 ORDER BY p.updated_at DESC LIMIT 50"""

# ---- schema (load_db.py) -----------------------------------------------------------------------
SCHEMA = [
    """CREATE TABLE manga (
  id INTEGER PRIMARY KEY, title TEXT NOT NULL, title_english TEXT, title_native TEXT, description TEXT,
  status TEXT, format TEXT, start_year INTEGER, end_year INTEGER, score REAL, popularity INTEGER,
  volumes INTEGER, chapter_count INTEGER NOT NULL, authors TEXT NOT NULL, genres TEXT NOT NULL,
  cover TEXT, banner TEXT, last_chapter_at TEXT NOT NULL, search TEXT NOT NULL)""",
    "CREATE TABLE genres (name TEXT PRIMARY KEY, count INTEGER NOT NULL)",
    """CREATE TABLE chapters (
  id INTEGER PRIMARY KEY, manga_id INTEGER NOT NULL REFERENCES manga(id), number INTEGER NOT NULL,
  title TEXT, pages INTEGER NOT NULL, published_at TEXT NOT NULL, UNIQUE (manga_id, number))""",
    "CREATE TABLE bookmarks (user_id INTEGER NOT NULL REFERENCES users(id), manga_id INTEGER NOT NULL REFERENCES manga(id), created_at TEXT NOT NULL, PRIMARY KEY (user_id, manga_id))",
    """CREATE TABLE progress (user_id INTEGER NOT NULL REFERENCES users(id), manga_id INTEGER NOT NULL REFERENCES manga(id),
  chapter_id INTEGER NOT NULL REFERENCES chapters(id), page INTEGER NOT NULL, updated_at TEXT NOT NULL,
  PRIMARY KEY (user_id, manga_id))""",
    "CREATE INDEX progress_recent ON progress (user_id, updated_at)",
    "CREATE INDEX manga_popularity ON manga (popularity)",
    "CREATE INDEX manga_updated ON manga (last_chapter_at)",
]
USERS_SQLITE = "CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, created_at TEXT NOT NULL)"
USERS_PG = "CREATE TABLE users (id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, created_at TEXT NOT NULL)"
