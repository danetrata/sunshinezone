#!/usr/bin/env bash
# Prepare a sunshinezone checkout on the host that runs Docker. Each step reports its result,
# skips work that is already done, and never overwrites a file.
#
# The script asks for the domain and the secrets. To skip a prompt, set SUNSHINEZONE_DOMAIN,
# TESLA_CLIENT_ID, TESLA_CLIENT_SECRET, or PJM_API_KEY in the environment (an empty PJM_API_KEY
# selects the ComEd feed). Secrets go into .env through shell builtins, so no process argument
# list holds a secret.

cd "$(dirname "$0")/.." || exit 1
results=()

report() {
	# $1 is the step name and $2 is ok, skipped, or FAILED.
	results+=("$2  $1")
	echo "   -> $2"
}

env_value() {
	# Print the value of key $1 in .env, or nothing when the key is empty or absent.
	local line
	while IFS= read -r line || [ -n "$line" ]; do
		case "$line" in
			"$1="*) printf '%s' "${line#*=}"; return ;;
		esac
	done < .env
}

set_env() {
	# Write key $1 with value $2 into .env with builtins only, keeping the other lines and mode 600.
	local line tmp=".env.tmp.$$" found=""
	( umask 077; : > "$tmp" )
	while IFS= read -r line || [ -n "$line" ]; do
		case "$line" in
			"$1="*) printf '%s=%s\n' "$1" "$2" >> "$tmp"; found=1 ;;
			*) printf '%s\n' "$line" >> "$tmp" ;;
		esac
	done < .env
	[ -n "$found" ] || printf '%s=%s\n' "$1" "$2" >> "$tmp"
	mv "$tmp" .env
}

ask() {
	# Ask for key $1 with prompt $2 when .env holds no value. $3 = secret hides the typing.
	local value
	if [ -n "$(env_value "$1")" ]; then
		echo "   $1 is already set in .env"
		return
	fi
	if [ -n "${!1+set}" ]; then
		value="${!1}"
	elif [ "$3" = secret ]; then
		read -r -s -p "   $2: " value; echo
	else
		read -r -p "   $2: " value
	fi
	if [ -n "$value" ]; then
		set_env "$1" "$value"
		echo "   $1 saved to .env"
	else
		echo "   $1 left empty"
	fi
}

echo "== 1/6 Check the tools"
missing=""
command -v docker >/dev/null 2>&1 || missing="$missing docker"
docker compose version >/dev/null 2>&1 || missing="$missing docker-compose-plugin"
command -v openssl >/dev/null 2>&1 || missing="$missing openssl"
if [ -n "$missing" ]; then
	echo "   install:$missing"
	report "tools" FAILED
	exit 1
fi
report "tools" ok

echo "== 2/6 Secrets in .env"
if [ ! -e .env ]; then
	( umask 077; cp .env.example .env )
	echo "   created .env from .env.example"
fi
chmod 600 .env
ask TESLA_CLIENT_ID "Tesla app client ID"
ask TESLA_CLIENT_SECRET "Tesla app client secret (hidden)" secret
ask PJM_API_KEY "PJM Data Miner key (hidden, leave empty to use the ComEd feed)" secret
if [ -n "$(env_value TESLA_CLIENT_ID)" ] && [ -n "$(env_value TESLA_CLIENT_SECRET)" ]; then
	report ".env" ok
else
	echo "   add the Tesla client ID and secret to .env, then run this script again"
	report ".env" FAILED
fi

echo "== 3/6 config.toml"
domain=""
if [ -e config.toml ]; then
	domain="$(sed -n 's/^domain = "\(.*\)"/\1/p' config.toml | head -n 1)"
	echo "   config.toml exists, so the script leaves the file unchanged (domain $domain)"
	report "config.toml" skipped
else
	domain="${SUNSHINEZONE_DOMAIN:-}"
	[ -n "$domain" ] || read -r -p "   Domain that will serve the public key (such as battery.example.org): " domain
	if ! printf '%s' "$domain" | grep -Eq '^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$'; then
		echo "   '$domain' is not a bare host name"
		report "config.toml" FAILED
		domain=""
	elif printf '%s' "$domain" | grep -iq tesla; then
		echo "   the Tesla app portal rejects a domain that contains the word tesla"
		report "config.toml" FAILED
		domain=""
	else
		source_name="pjm"
		[ -n "$(env_value PJM_API_KEY)" ] || source_name="comed"
		sed -e "s|^source = \"pjm\"|source = \"$source_name\"|" \
			-e "s|^domain = \"example.com\"|domain = \"$domain\"|" \
			-e "s|^redirect_uri = \"https://example.com/callback\"|redirect_uri = \"https://$domain/callback\"|" \
			config.example.toml > config.toml
		echo "   created config.toml for $domain with prices from $source_name"
		report "config.toml" ok
	fi
fi

echo "== 4/6 Key pair for the Fleet API"
if [ -e keys/public-key.pem ]; then
	echo "   keys/public-key.pem exists"
	report "keys" skipped
else
	mkdir -p keys
	( umask 077; openssl ecparam -name prime256v1 -genkey -noout -out keys/private-key.pem ) &&
		openssl ec -in keys/private-key.pem -pubout -out keys/public-key.pem 2>/dev/null
	if [ -s keys/public-key.pem ]; then
		chmod 600 keys/private-key.pem
		echo "   created keys/private-key.pem (mode 600, keep a backup) and keys/public-key.pem"
		report "keys" ok
	else
		report "keys" FAILED
	fi
fi

echo "== 5/6 Image and data folder"
mkdir -p data
if [ ! -f config.toml ] || [ ! -f .env ]; then
	# Compose mounts config.toml, and Docker creates a folder in place of a missing file.
	echo "   config.toml and .env must exist first"
	report "image and data" FAILED
elif docker compose build -q; then
	# The service runs as uid 65532, so uid 65532 owns /data.
	if docker compose run --rm --no-deps --user 0:0 --entrypoint chown sunshinezone 65532:65532 /data; then
		report "image and data" ok
	else
		report "image and data" FAILED
	fi
else
	report "image and data" FAILED
fi

echo "== 6/6 What to enter and serve"
if [ -n "$domain" ]; then
	cat <<EOF
   Values for the Tesla Fleet API app:
     Allowed origin:  https://$domain
     Redirect URI:    https://$domain/callback
     Scopes:          energy_device_data and energy_cmds

   The Fleet API reads the public key from this address.
     https://$domain/.well-known/appspecific/com.tesla.3p.public-key.pem
   This Caddy site block serves the key.

EOF
	if [ -e keys/public-key.pem ]; then
		scripts/caddy-snippet.sh "$domain" keys/public-key.pem
	fi
	report "values" ok
else
	echo "   set tesla.domain in config.toml first"
	report "values" FAILED
fi

echo
echo "Summary:"
printf '   %s\n' "${results[@]}"
echo
echo "After the domain serves the key, run the setup command next."
echo "   docker compose run --rm sunshinezone setup"
