CREATE ROLE neondb_owner WITH LOGIN SUPERUSER PASSWORD 'docuverify-owner-dev-only';
CREATE ROLE docuverify_app WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD 'docuverify-app-dev-only';
CREATE DATABASE docuverify OWNER neondb_owner;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT CONNECT ON DATABASE docuverify TO docuverify_app;
