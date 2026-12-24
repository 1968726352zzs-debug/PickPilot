-- 仅在第一次创建本机开发库时，由管理员连接维护库 postgres 执行。
-- 应用密码通过本次 psql 子进程临时传入。项目里只保留凭据别名。
-- 任一对象已存在时停止，避免覆盖原有角色、重置密码或接管其他库。
\set ON_ERROR_STOP on
\getenv app_password PICKPILOT_SETUP_PASSWORD
\if :{?app_password}
\else
    DO $$ BEGIN RAISE EXCEPTION '缺少应用口令'; END $$;
\endif
DO $$
BEGIN
    IF current_database() <> 'postgres' OR
       EXISTS (SELECT 1 FROM pg_database WHERE datname = 'PickPilot') OR
       EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'pickpilot') THEN
        RAISE EXCEPTION '需要在维护库中执行，且目标库和应用角色必须尚未创建';
    END IF;
END $$;

-- 数据库所有者可迁移本库表结构，无需授予超级用户、建库和管理其他角色的权限。
CREATE ROLE pickpilot WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
    NOREPLICATION NOBYPASSRLS PASSWORD :'app_password';
\unset app_password

-- PostgreSQL 要求 CREATE DATABASE 在事务块外单独执行。双引号保留库名大小写。
CREATE DATABASE "PickPilot" OWNER pickpilot ENCODING 'UTF8' TEMPLATE template0;
REVOKE ALL ON DATABASE "PickPilot" FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE "PickPilot" TO pickpilot;
