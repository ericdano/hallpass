-- Hall Pass: its own database and SQL login (Hall Pass's data on SQL Server, DB_ENGINE=mssql).
--
-- Run once in SSMS as a sysadmin. Change the password first. Then set MSSQL_SERVER,
-- MSSQL_DATABASE, MSSQL_USER and MSSQL_PASSWORD in docker-compose.yml / .env (the Aeries
-- copy uses the same login: AERIES_USER / AERIES_PASSWORD).
--
-- Tables: the app creates them itself in the "hallpass" schema on first start (schema.sql),
-- which is why the login gets db_ddladmin. If you'd rather not allow that, run schema.sql
-- yourself in the Hallpass database, drop db_ddladmin, and set AUTO_CREATE_SCHEMA=0.

CREATE DATABASE Hallpass;
GO

CREATE LOGIN hallpass_app WITH PASSWORD = 'Change-Me-To-A-Long-Password!1', CHECK_POLICY = ON;
GO

USE Hallpass;
GO
CREATE USER hallpass_app FOR LOGIN hallpass_app;
ALTER ROLE db_datareader ADD MEMBER hallpass_app;
ALTER ROLE db_datawriter ADD MEMBER hallpass_app;
ALTER ROLE db_ddladmin   ADD MEMBER hallpass_app;   -- creates/updates the hallpass tables
GO

-- Read-only access to the local Aeries copy (1_aeries_local_copy.sql). Skip if you use the API.
USE LocalAeries;
GO
CREATE USER hallpass_app FOR LOGIN hallpass_app;
ALTER ROLE db_datareader ADD MEMBER hallpass_app;
GO
