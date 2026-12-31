-- Local Docker Compose Postgres initialization
-- Creates the `keycloak`, `aegispub`, and `matrix_e2ee` databases alongside `reef` and enables pgvector.
CREATE EXTENSION IF NOT EXISTS vector;
SELECT 'CREATE DATABASE keycloak'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'keycloak')\gexec
SELECT 'CREATE DATABASE aegispub'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'aegispub')\gexec
SELECT 'CREATE DATABASE matrix_e2ee'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'matrix_e2ee')\gexec
