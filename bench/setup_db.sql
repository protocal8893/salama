-- Benchmark database for the db-* scenarios.
-- psql -U postgres -f bench/setup_db.sql
CREATE USER bench WITH PASSWORD 'bench';
CREATE DATABASE bench OWNER bench;
\c bench
SET ROLE bench;
CREATE TABLE users (id int PRIMARY KEY, name text NOT NULL, email text NOT NULL, score int NOT NULL);
INSERT INTO users SELECT g, 'user' || g, 'user' || g || '@example.com', (g * 7) % 1000 FROM generate_series(1, 10000) g;
CREATE INDEX users_score_idx ON users (score DESC, id);
