-- An ordinary role: the tests check rules that a superuser would bypass.
-- CREATEDB lets the tests make and drop their own disposable databases.
CREATE ROLE steward LOGIN CREATEDB;
CREATE DATABASE steward OWNER steward;
