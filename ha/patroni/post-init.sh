#!/bin/sh
set -eu
if psql -U postgres -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='ai_business_os'" | grep -q 1; then
  exit 0
fi
psql -v ON_ERROR_STOP=1 -U postgres -d postgres -c 'CREATE DATABASE ai_business_os OWNER aurora'
