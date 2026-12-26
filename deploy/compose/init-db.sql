-- Local Docker Compose Postgres initialization
-- Creates the `keycloak` and `gotosocial` (Reef Commons) databases alongside `reef` and enables pgvector.
CREATE EXTENSION IF NOT EXISTS vector;
SELECT 'CREATE DATABASE keycloak'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'keycloak')\gexec
SELECT 'CREATE DATABASE gotosocial'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'gotosocial')\gexec
