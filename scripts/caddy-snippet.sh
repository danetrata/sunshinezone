#!/usr/bin/env bash
# Print a Caddy site block that serves the app's public key and the sign-in landing page.
# Usage: scripts/caddy-snippet.sh DOMAIN [PUBLIC_KEY_FILE]

domain="${1:-}"
key_file="${2:-keys/public-key.pem}"

if [ -z "$domain" ]; then
	echo "usage: $0 DOMAIN [PUBLIC_KEY_FILE]" >&2
	exit 2
fi
if [ ! -r "$key_file" ]; then
	echo "cannot read the public key file $key_file" >&2
	exit 2
fi
if grep -q PRIVATE "$key_file"; then
	echo "$key_file holds a private key, and the web server must serve only the public key" >&2
	exit 2
fi
# Caddy ends a backtick string at the next backtick, so the key file must hold none.
if grep -q '`' "$key_file"; then
	echo "$key_file holds a backtick, so the file is not a PEM public key" >&2
	exit 2
fi

key="$(cat "$key_file")"

cat <<EOF
$domain {
	handle /.well-known/appspecific/com.tesla.3p.public-key.pem {
		header Content-Type "application/x-pem-file"
		respond \`$key
\` 200
	}
	handle /callback {
		header Content-Type "text/plain; charset=utf-8"
		header Cache-Control "no-store"
		respond "Sign-in finished. Copy the full address from the address bar and paste it into the login prompt." 200
	}
	handle / {
		header Content-Type "text/plain; charset=utf-8"
		respond "$domain" 200
	}
	handle {
		abort
	}
}
EOF
