#!/bin/sh
# Print the Calendar MCP endpoint URL, as the server derives it:
#   https://<domain>/app/<MCP_API_KEY>/<sha256(MD5_SALT + MCP_API_KEY)>/mcp
#
# THE PRINTED URL IS THE SECRET: it contains the API key and its hash. Paste it only
# into the MCP client's configuration, never into tickets, chats or shared logs.
#
# MCP_API_KEY and MD5_SALT are read from the environment only, never from arguments
# (arguments are visible in `ps` and saved in shell history). stdout carries the
# URL alone; the public health URL goes to stderr. Nothing is copied anywhere.
#
# Usage: get_mcp_url.sh [--no-https] [domain]     (default domain: your-domain.com)
set -eu

scheme=https
if [ "${1:-}" = "--no-https" ]; then
    scheme=http
    shift
fi
if [ "$#" -gt 1 ]; then
    echo "Usage: $0 [--no-https] [domain]" >&2
    echo "Pass the key in the MCP_API_KEY environment variable, not as an argument." >&2
    exit 2
fi
domain=${1:-your-domain.com}

if [ -z "${MCP_API_KEY:-}" ]; then
    echo "MCP_API_KEY is not set in the environment (MD5_SALT is optional)." >&2
    exit 1
fi

if command -v sha256sum >/dev/null 2>&1; then
    hash=$(printf '%s' "${MD5_SALT:-}${MCP_API_KEY}" | sha256sum | cut -d' ' -f1)
else
    hash=$(printf '%s' "${MD5_SALT:-}${MCP_API_KEY}" | shasum -a 256 | cut -d' ' -f1)
fi

printf 'Health (public): %s://%s/app/health\n' "$scheme" "$domain" >&2
printf '%s://%s/app/%s/%s/mcp\n' "$scheme" "$domain" "$MCP_API_KEY" "$hash"
