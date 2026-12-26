-- Local Docker Compose Postgres initialization
-- Creates the `keycloak` database alongside the default `reef` database and enables pgvector.
CREATE EXTENSION IF NOT EXISTS vector;
SELECT 'CREATE DATABASE keycloak'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'keycloak')\gexec
