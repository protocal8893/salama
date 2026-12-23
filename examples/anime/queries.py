"""All SQL used by the API (Postgres syntax with $n placeholders; db.py adapts it for SQLite).

app_salama.py and app_fastapi.py both go through routes.py, so both run exactly these statements.
"""
from __future__ import annotations

CARD = ("a.id, a.title, a.title_english, a.poster_url, a.score, a.year, a.type, a.status, a.episodes_total, "
        "a.genres_text")

HOME_TRENDING = f"SELECT {CARD} FROM anime a WHERE a.simulcast ORDER BY a.popularity LIMIT 12"
HOME_POPULAR = f"SELECT {CARD} FROM anime a ORDER BY a.popularity LIMIT 12"
HOME_TOP_RATED = f"SELECT {CARD} FROM anime a WHERE a.score IS NOT NULL ORDER BY a.score DESC, a.popularity LIMIT 12"
HOME_HERO = ("SELECT a.id, a.title, a.title_english, a.synopsis, a.poster_url, a.trailer_youtube_id, a.genres_text, "
             "a.score FROM anime a WHERE a.trailer_ok ORDER BY a.popularity LIMIT 5")
LATEST_EPISODES = ("SELECT e.id, e.anime_id, e.number, e.title, e.aired_at, a.title AS anime_title, a.poster_url "
                   "FROM (SELECT id, anime_id, number, title, aired_at FROM episodes "
                   "      ORDER BY aired_at DESC, id DESC LIMIT 100) e "  # routes keeps the newest one per anime
                   "JOIN anime a ON a.id = e.anime_id ORDER BY e.aired_at DESC, e.id DESC")

SORTS = {
    "popularity": "a.popularity",
    "score": "a.score DESC NULLS LAST, a.popularity",
    "title": "a.title, a.id",
    "newest": "a.aired_from DESC NULLS LAST, a.popularity",
    "episodes": "a.episodes_total DESC NULLS LAST, a.popularity",
}


def search(q: str | None, genres: list[str], status: str | None, type_: str | None, year: int | None,
           studio: str | None, sort: str, limit: int, offset: int) -> tuple[str, list, str, list]:
    """Browse/search: (page query, its args, count query, its args). Several genres mean "has all of them"."""
    where: list[str] = []
    args: list = []

    def arg(value) -> str:
        args.append(value)
        return f"${len(args)}"

    if q:
        like = "%" + q.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where.append(f"a.search_text LIKE {arg(like)} ESCAPE '\\'")
    if status:
        where.append(f"a.status = {arg(status)}")
    if type_:
        where.append(f"a.type = {arg(type_)}")
    if year:
        where.append(f"a.year = {arg(year)}")
    for g in genres:
        where.append("a.id IN (SELECT ag.anime_id FROM anime_genres ag JOIN genres g ON g.id = ag.genre_id "
                     f"WHERE g.name = {arg(g)})")
    if studio:
        where.append("a.id IN (SELECT ast.anime_id FROM anime_studios ast JOIN studios s ON s.id = ast.studio_id "
                     f"WHERE s.name = {arg(studio)})")
    cond = " WHERE " + " AND ".join(where) if where else ""
    count_sql, count_args = f"SELECT count(*) FROM anime a{cond}", list(args)
    sql = f"SELECT {CARD} FROM anime a{cond} ORDER BY {SORTS[sort]} LIMIT {arg(limit)} OFFSET {arg(offset)}"
    return sql, args, count_sql, count_args

ANIME_DETAIL = (
    "SELECT a.id, a.anilist_id, a.title, a.title_english, a.title_japanese, a.synopsis, a.type, a.status, a.season, "
    "a.year, a.score, a.popularity, a.members, a.episodes_total, a.duration_min, a.aired_from, a.airing_day, "
    "a.poster_url, a.trailer_youtube_id, a.genres_text, a.studios_text, "
    "(SELECT CAST(avg(r.rating) AS DOUBLE PRECISION) FROM reviews r WHERE r.anime_id = a.id) AS user_rating, "
    "(SELECT count(*) FROM reviews r WHERE r.anime_id = a.id) AS review_count, "
    "(SELECT count(*) FROM episodes e WHERE e.anime_id = a.id) AS episode_count, "
    "(SELECT min(e.id) FROM episodes e WHERE e.anime_id = a.id AND e.number = 1) AS first_episode_id "
    "FROM anime a WHERE a.id = $1")
ANIME_EXISTS = "SELECT id FROM anime WHERE id = $1"
ANIMES_EXIST = "SELECT id FROM anime WHERE id = ANY($1)"  # the same for many requests at once (salama.Loader)
WATCHLIST_STATUS = "SELECT status FROM watchlist WHERE user_id = $1 AND anime_id = $2"
EPISODES = ("SELECT id, number, title, duration_sec, aired_at, views FROM episodes WHERE anime_id = $1 "
            "ORDER BY number")
EPISODES_PROGRESS = ("SELECT h.episode_id, h.progress_sec, h.completed FROM watch_history h "
                     "JOIN episodes e ON e.id = h.episode_id WHERE h.user_id = $1 AND e.anime_id = $2")
RELATED = (f"SELECT {CARD}, count(*) AS shared FROM anime_genres x "
           "JOIN anime_genres y ON y.genre_id = x.genre_id AND y.anime_id <> x.anime_id "
           "JOIN anime a ON a.id = y.anime_id WHERE x.anime_id = $1 "
           "GROUP BY a.id ORDER BY shared DESC, a.popularity LIMIT 12")
REVIEWS = ("SELECT r.id, r.rating, r.text, r.created_at, u.username, u.display_name, COUNT(*) OVER () AS total "
           "FROM reviews r JOIN users u ON u.id = r.user_id WHERE r.anime_id = $1 "
           "ORDER BY r.created_at DESC, r.id DESC LIMIT $2 OFFSET $3")
# one review per user and anime: posting again replaces it
INSERT_REVIEW = ("INSERT INTO reviews (user_id, anime_id, rating, text, created_at) VALUES ($1, $2, $3, $4, $5) "
                 "ON CONFLICT (user_id, anime_id) DO UPDATE SET rating = EXCLUDED.rating, text = EXCLUDED.text, "
                 "created_at = EXCLUDED.created_at RETURNING id, rating, text, created_at")
# schema changes for databases made before them (run at startup; see migrate.py)
ENSURE_SCHEMA = ["CREATE UNIQUE INDEX IF NOT EXISTS reviews_user_anime ON reviews (user_id, anime_id)"]

# events (events.py): raw events, no foreign keys (written in bulk); per-day counters for "trending"
EVENTS_SCHEMA_PG = [
    "CREATE TABLE IF NOT EXISTS events (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, at timestamptz NOT NULL, "
    "kind smallint NOT NULL, anime_id int NOT NULL, episode_id int, user_id int, seconds int NOT NULL DEFAULT 0)",
    "CREATE INDEX IF NOT EXISTS events_at ON events (at)",
    "CREATE TABLE IF NOT EXISTS anime_daily (day date NOT NULL, anime_id int NOT NULL, views bigint NOT NULL DEFAULT 0, "
    "clicks bigint NOT NULL DEFAULT 0, watch_seconds bigint NOT NULL DEFAULT 0, PRIMARY KEY (day, anime_id))",
    "CREATE INDEX IF NOT EXISTS anime_daily_top ON anime_daily (day, views DESC)",
]
EVENTS_SCHEMA_SQLITE = [
    "CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, at TEXT NOT NULL, kind INTEGER NOT NULL, "
    "anime_id INTEGER NOT NULL, episode_id INTEGER, user_id INTEGER, seconds INTEGER NOT NULL DEFAULT 0)",
    "CREATE INDEX IF NOT EXISTS events_at ON events (at)",
    "CREATE TABLE IF NOT EXISTS anime_daily (day TEXT NOT NULL, anime_id INTEGER NOT NULL, views INTEGER NOT NULL DEFAULT 0, "
    "clicks INTEGER NOT NULL DEFAULT 0, watch_seconds INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day, anime_id))",
    "CREATE INDEX IF NOT EXISTS anime_daily_top ON anime_daily (day, views DESC)",
]
TRENDING_TODAY = (f"SELECT {CARD}, d.views, d.clicks, d.watch_seconds FROM anime_daily d JOIN anime a ON a.id = d.anime_id "
                  "WHERE d.day = $1 ORDER BY d.views DESC, d.watch_seconds DESC, a.popularity LIMIT $2")
ANIME_IDS = "SELECT id FROM anime"

EPISODE = ("SELECT e.id, e.anime_id, e.number, e.title, e.duration_sec, e.aired_at, e.youtube_id, e.views, "
           "a.title AS anime_title, a.title_english AS anime_title_english, a.poster_url, a.episodes_total "
           "FROM episodes e JOIN anime a ON a.id = e.anime_id WHERE e.id = $1")
EPISODE_NEIGHBOURS = ("SELECT id, number FROM episodes WHERE anime_id = $1 AND (number = $2 OR number = $3) "
                      "ORDER BY number")
EPISODE_PROGRESS = "SELECT progress_sec, completed FROM watch_history WHERE user_id = $1 AND episode_id = $2"
EPISODE_DURATION = "SELECT duration_sec FROM episodes WHERE id = $1"
EPISODE_DURATIONS = "SELECT id, duration_sec FROM episodes WHERE id = ANY($1)"
COMMENTS = ("SELECT c.id, c.parent_id, c.text, c.created_at, u.username, u.display_name, COUNT(*) OVER () AS total "
            "FROM comments c JOIN users u ON u.id = c.user_id WHERE c.episode_id = $1 "
            "ORDER BY c.created_at DESC, c.id DESC LIMIT $2 OFFSET $3")
COMMENT_EPISODE = "SELECT episode_id, user_id FROM comments WHERE id = $1"
INSERT_COMMENT = ("INSERT INTO comments (episode_id, user_id, parent_id, text, created_at) VALUES ($1, $2, $3, $4, $5) "
                  "RETURNING id, parent_id, text, created_at")
DELETE_COMMENT = "DELETE FROM comments WHERE id = $1"

GENRES = ("SELECT g.name, count(*) AS anime_count FROM genres g JOIN anime_genres ag ON ag.genre_id = g.id "
          "GROUP BY g.name ORDER BY g.name")
STUDIOS = ("SELECT s.name, count(*) AS anime_count FROM studios s JOIN anime_studios ast ON ast.studio_id = s.id "
           "GROUP BY s.name ORDER BY anime_count DESC, s.name LIMIT $1")
SCHEDULE = f"SELECT {CARD}, a.airing_day FROM anime a WHERE a.simulcast ORDER BY a.airing_day, a.popularity"

USER_BY_NAME = "SELECT id, username, display_name, password_hash FROM users WHERE username = $1"
SET_PASSWORD_HASH = "UPDATE users SET password_hash = $1 WHERE id = $2"
USER_EXISTS = "SELECT id FROM users WHERE username = $1 OR (email IS NOT NULL AND email = $2)"
INSERT_USER = ("INSERT INTO users (username, display_name, email, password_hash, lang, created_at) "
               "VALUES ($1, $2, $3, $4, $5, $6) RETURNING id, username, display_name")
ME = ("SELECT u.id, u.username, u.display_name, u.email, u.lang, u.created_at, "
      "(SELECT count(*) FROM watchlist w WHERE w.user_id = u.id) AS watchlist_count, "
      "(SELECT count(*) FROM watch_history h WHERE h.user_id = u.id AND h.completed) AS episodes_watched, "
      "(SELECT count(*) FROM reviews r WHERE r.user_id = u.id) AS review_count FROM users u WHERE u.id = $1")
PROFILE = ("SELECT u.id, u.username, u.display_name, u.created_at, "
           "(SELECT count(*) FROM reviews r WHERE r.user_id = u.id) AS review_count FROM users u WHERE u.username = $1")
PROFILE_REVIEWS = ("SELECT r.id, r.rating, r.text, r.created_at, a.id AS anime_id, a.title AS anime_title "
                   "FROM reviews r JOIN anime a ON a.id = r.anime_id WHERE r.user_id = $1 "
                   "ORDER BY r.created_at DESC LIMIT 5")

WATCHLIST = (f"SELECT {CARD}, w.status AS list_status, w.added_at FROM watchlist w JOIN anime a ON a.id = w.anime_id "
             "WHERE w.user_id = $1 ORDER BY w.added_at DESC")
UPSERT_WATCHLIST = ("INSERT INTO watchlist (user_id, anime_id, status, added_at) VALUES ($1, $2, $3, $4) "
                    "ON CONFLICT (user_id, anime_id) DO UPDATE SET status = excluded.status")
DELETE_WATCHLIST = "DELETE FROM watchlist WHERE user_id = $1 AND anime_id = $2"
HISTORY = ("SELECT h.episode_id, h.progress_sec, h.completed, h.watched_at, e.number, e.title, e.duration_sec, "
           "a.id AS anime_id, a.title AS anime_title, a.poster_url, COUNT(*) OVER () AS total "
           "FROM watch_history h JOIN episodes e ON e.id = h.episode_id JOIN anime a ON a.id = e.anime_id "
           "WHERE h.user_id = $1 ORDER BY h.watched_at DESC, h.id DESC LIMIT $2 OFFSET $3")
CONTINUE_WATCHING = (
    "SELECT x.episode_id, x.progress_sec, x.watched_at, e.number, e.title, e.duration_sec, a.id AS anime_id, "
    "a.title AS anime_title, a.poster_url FROM ("
    "  SELECT h.episode_id, h.progress_sec, h.completed, h.watched_at, e2.anime_id, "
    "  ROW_NUMBER() OVER (PARTITION BY e2.anime_id ORDER BY h.watched_at DESC, h.id DESC) AS rn "
    "  FROM watch_history h JOIN episodes e2 ON e2.id = h.episode_id WHERE h.user_id = $1 AND NOT h.completed) x "
    "JOIN episodes e ON e.id = x.episode_id JOIN anime a ON a.id = x.anime_id "
    "WHERE x.rn = 1 ORDER BY x.watched_at DESC LIMIT 12")  # newest unfinished episode per anime
UPSERT_PROGRESS = ("INSERT INTO watch_history (user_id, episode_id, progress_sec, completed, watched_at) "
                   "VALUES ($1, $2, $3, $4, $5) ON CONFLICT (user_id, episode_id) DO UPDATE SET "
                   "progress_sec = excluded.progress_sec, completed = excluded.completed OR watch_history.completed, "
                   "watched_at = excluded.watched_at")

STATS = ("SELECT (SELECT count(*) FROM anime) AS anime, (SELECT count(*) FROM episodes) AS episodes, "
         "(SELECT count(*) FROM users) AS users, (SELECT count(*) FROM reviews) AS reviews, "
         "(SELECT count(*) FROM comments) AS comments, (SELECT count(*) FROM watch_history) AS watch_history")
