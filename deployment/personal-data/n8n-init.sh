set -eu
role_password=$(cat /run/secrets/n8n_db_password)
case "$role_password" in
  ''|*[!a-f0-9]*) exit 1 ;;
esac
[ "${#role_password}" -eq 64 ]
printf "SET log_min_error_statement='panic'; CREATE ROLE n8n_owner LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD '%s'; ALTER DATABASE n8n OWNER TO n8n_owner; REVOKE ALL ON DATABASE n8n, postgres, template1 FROM PUBLIC; GRANT CONNECT ON DATABASE n8n TO n8n_owner;" "$role_password" |
  psql -X -v ON_ERROR_STOP=1 -U n8n_admin -d postgres
unset role_password
