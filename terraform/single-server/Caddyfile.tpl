# =============================================================================
# Kagura Memory Cloud — Caddy reverse proxy (production, blue-green template)
# =============================================================================
# This is the SOURCE TEMPLATE — edit THIS file (e.g. to set your domain).
# scripts/deploy.sh renders it to ./Caddyfile via envsubst. That generated
# ./Caddyfile is gitignored and must NOT be edited or committed directly.
#
# Placeholder:
#   ${API_UPSTREAM} — replaced with "api-blue" or "api-green" at deploy time
#
# TLS is terminated here using a Cloudflare Origin CA certificate. Cloudflare
# sits in front in "Full (strict)" mode, so client → Cloudflare and
# Cloudflare → Caddy are both TLS, but the origin cert doesn't need to be
# publicly trusted — only trusted by Cloudflare, which Cloudflare Origin CA
# certs are by construction.
#
# Place the cert and key at:
#   /etc/caddy/origin-ca/cert.pem
#   /etc/caddy/origin-ca/key.pem
# (These are mounted into the caddy container from the host.)
# =============================================================================

{
	# ACME contact: none is set. The main site uses the origin certificate
	# below and never reaches a CA; only the optional custom-domain site
	# (after the main site) obtains certificates. To give the CA a contact
	# for that account, add a line `email <your address>` here.

	# Custom domains of public MCP endpoints (optional, off as shipped): the
	# three lines below and the site after the main site carry the
	# public-mcp-domains marker and go on and off together. See README.md
	# "Custom domains (optional)". The proxy asks the API before it obtains a
	# certificate for a name and appends ?domain=<name> to this address.
#public-mcp-domains# 	on_demand_tls {
#public-mcp-domains# 		ask http://${API_UPSTREAM}:8080/internal/public-mcp-domains/tls-permission
#public-mcp-domains# 	}

	# Production sizing
	servers {
		max_header_size 16KB
	}

	# Default logger — the OTHER place a request is written down (#1591).
	# The site's `log` block below only configures its ACCESS logger. When a
	# handler fails — an upstream that is down or restarting, i.e. every 502 —
	# Caddy writes a second line about the same request, logger
	# http.log.error.*, and that one goes through this default logger: stderr,
	# so the same container log file, with the full request URI and headers. An
	# invitee who opens a /join/<token> link while the frontend is being
	# recreated (`deploy.sh --web`) is all it takes. So the default logger gets
	# the same scrub: the request>uri rewrite and the six header deletes, kept
	# identical to the site block — the full explanation is there. Error lines
	# carry no response headers, hence no Location / Refresh rule here.
	#
	# What this does NOT change: the output stays stderr, the level stays INFO,
	# and the lines stay JSON (without a TTY — any compose service — JSON
	# already is Caddy's default encoding, so `wrap json` only states it).
	# Access lines are still kept out of this logger by Caddy itself, so nothing
	# is written twice. The default logger is instance-wide: error lines of
	# sibling vhosts from the extension point get the same scrub, and nothing
	# else of them changes. So there, too, every `code`, `return_to`, `invite`
	# and `token` value reads REDACTED, whatever the sibling uses the name for.
	log default {
		format filter {
			wrap json
			fields {
				request>uri regexp `(/join/)[^/?#\s]+|(/beta-invites/)[^/?#\s]+(/preview)|([?&]invite=)[^&#\s]+|(/invite/)[^/?#\s]+|(/v1/invitations/)[A-Za-z0-9_-]{20,}|(%2[Ff]invite%2[Ff])[A-Za-z0-9_-]+|(kmc_oidc_(?:code|at|rt)_)[A-Za-z0-9_-]+|([?&]token=)[^&#\s]+|(/oauth/authorize/?\?)[^#\s]+|(/auth/(?:google|github)/callback/?\?)[^#\s]+|([?&]return_to=)(?:[^&#\s]*/oauth/authorize/?\?[^#\s]+|[^&#\s]+)|([?&]code=(?:kmc_oidc_code_)?)[^&#\s]+` `${1}${2}${4}${5}${6}${7}${8}${9}${10}${11}${12}${13}REDACTED${3}`
				request>headers>Referer delete
				request>headers>Cookie delete
				request>headers>Next-Router-State-Tree delete
				request>headers>Next-Url delete
				request>headers>X-Resource-Api-Key delete
				request>headers>Kagura-Visitor delete
			}
		}
	}
}

# Replace memory.kagura-ai.com with your domain in this template file.
# scripts/deploy.sh generates Caddyfile from this via envsubst.
memory.kagura-ai.com {
	tls /etc/caddy/origin-ca/cert.pem /etc/caddy/origin-ca/key.pem

	encode zstd gzip

	# /api/v1/workers/* is internal-only — must precede the /api/* catch-all.
	# The co-resident ai-worker reaches this via the Docker internal network
	# directly on the API container port; it must never be reachable through
	# public ingress. Return 404 (not 403) to avoid confirming the path exists.
	handle /api/v1/workers* {
		respond 404
	}

	# /internal/* is the billing-service entitlement-push surface (#954): it
	# writes plan tier + addon quota, authenticated only by BILLING_SERVICE_TOKEN.
	# Like /api/v1/workers/*, it is reachable only over the internal Docker
	# network and must never be served through public ingress — block it at the
	# edge as defense-in-depth on top of the token. 404 (not 403) so the path is
	# not confirmed. deploy.sh `verify_internal_blocked` fails the deploy if this
	# block ever goes missing.
	handle /internal* {
		respond 404
	}

	# -------------------------------------------------------------------------
	# Backend API (FastAPI on :8080) — blue-green upstream
	# -------------------------------------------------------------------------
	handle /api/* {
		reverse_proxy ${API_UPSTREAM}:8080
	}

	handle /health {
		reverse_proxy ${API_UPSTREAM}:8080
	}

	# /readiness is intentionally NOT exposed through Caddy.
	# deploy.sh probes it from inside the container via `docker compose exec`.

	handle /docs* {
		reverse_proxy ${API_UPSTREAM}:8080
	}

	handle /redoc* {
		reverse_proxy ${API_UPSTREAM}:8080
	}

	handle /openapi.json {
		reverse_proxy ${API_UPSTREAM}:8080
	}

	handle /.well-known/* {
		reverse_proxy ${API_UPSTREAM}:8080
	}

	handle /oauth/* {
		reverse_proxy ${API_UPSTREAM}:8080
	}

	# Isolated OpenID Connect provider: discovery, keys, authorization and tokens.
	# Keep this ahead of the frontend catch-all, as with the existing OAuth paths.
	handle /oidc/* {
		reverse_proxy ${API_UPSTREAM}:8080
	}

	# -------------------------------------------------------------------------
	# MCP Streamable HTTP / SSE
	#   flush_interval -1 is CRITICAL for SSE: without it Caddy buffers chunks
	#   and the client never sees events until the stream closes.
	# -------------------------------------------------------------------------
	handle /mcp* {
		reverse_proxy ${API_UPSTREAM}:8080 {
			flush_interval -1
			transport http {
				read_timeout  24h
				write_timeout 24h
			}
		}
	}

	# -------------------------------------------------------------------------
	# Frontend (Next.js standalone on :3000) — catch-all
	# -------------------------------------------------------------------------
	handle {
		reverse_proxy web:3000
	}

	# -------------------------------------------------------------------------
	# Access log — JSON on stdout, closed-beta invite tokens scrubbed (#1591)
	# -------------------------------------------------------------------------
	# A /join/<token> invite link (#1581) is a credential that travels in the
	# URL. The API scrubs it from its own logs, but this proxy records every
	# request by itself: a bare `format json` writes live invite links into the
	# access log, where they stay until the line is rotated out. The `filter`
	# encoder below replaces the token slot with the literal REDACTED — the line
	# still shows THAT an invite route was hit — in the three URL shapes that
	# carry it:
	#     /join/<token>    /api/v1/beta-invites/<token>/preview    ?invite=<token>
	# and in the three that carry a workspace invitation token, a join
	# credential with a lifetime of up to a year (or none):
	#     /invite/<token>    /api/v1/invitations/<token>    %2Finvite%2F<token>
	# (the last is the landing URL percent-encoded in another address; the
	# preview slot is matched by token shape so the token-free
	# /api/v1/invitations/accept and /pending keep their path), and in the two
	# response headers that repeat a request path (the frontend answers
	# /join/<token>/ or /invite/<token>/ with a 308 whose Location and Refresh
	# name the slash-less URL). Whatever sits in a path slot is redacted, not
	# only a well-formed token: a pasted link with a trailing %20 is still a
	# link. The isolated OIDC provider also returns a short-lived credential in
	# a redirect's Location header. Its code/access/refresh prefixes are scrubbed
	# in request URIs and Location/Refresh, including the default error logger.
	# The emailed one-time links carry their token as ?token= — password reset
	# and set-up (#1678) and email sign-up (#1734):
	#     /password/reset?token=    /password/setup?token=    /signup/verify?token=
	# — so any `token` query parameter is redacted too.
	# Sign-in and authorize requests are left out the way the API leaves them
	# out of its own log: the whole query of /api/v1/oauth/authorize (the
	# client's state and PKCE challenge) and of the callback of a Google or
	# GitHub sign-in (authorization code and state), the value of `return_to`,
	# which repeats an authorize address at the sign-in routes and in the
	# Location to the sign-in page, and the value of `code`, which the redirect
	# back to an app carries.
	# Other requests — /api/v1/memories?..., /mcp, / — retain their diagnostics.
	#
	# Six request headers are dropped outright:
	#   Referer                 a browser on the /join page may attach the URL to
	#                           every sub-request (#1588 asks it not to)
	#   Next-Router-State-Tree  the Next.js client sends the current route, dynamic
	#   Next-Url                segment included, on its data/prefetch requests
	#   Cookie                  session material has no business in an access log
	#   X-Resource-Api-Key      the resource token an ingester authenticates
	#                           POST /api/v1/resources/<slug>/events with. Caddy
	#                           redacts only Authorization / Proxy-Authorization /
	#                           Cookie by itself, so this credential header needs
	#                           its own delete. Written in Go's canonical form
	#                           (X-Resource-Api-Key): that is the key Caddy logs,
	#                           the lookup is case-sensitive, and the API's own
	#                           spelling X-Resource-API-Key would match nothing.
	#   Kagura-Visitor          the visitor value a server sends with a key bound
	#                           to a public context, on the REST public search
	#                           (#3035); the application never stores it as sent,
	#                           so the proxy log must not either.
	#
	# Syntax notes — each is pinned by scripts/tests/log_hygiene_static.bats and
	# proven against the real image by scripts/tests/caddy_log_scrub_live.bats:
	#   - A field takes ONE filter and a Caddyfile has no variables, so the same
	#     pattern is written FOUR times: the three `regexp` lines here and the
	#     request>uri line of `log default` in the global options at the top of
	#     this file. Change all four together — and the header deletes in both
	#     blocks.
	#   - ${N} is the regexp's capture-group reference, not a placeholder. Only
	#     the alternative that matched has non-empty groups, so ${1}${2}${4} is
	#     "whichever prefix matched" and ${3} the /preview suffix. It survives
	#     deploy.sh's envsubst because that runs with an explicit allow-list
	#     (the API upstream variable, nothing else). Keep the marker free of
	#     braces so Caddy can never read it as a {placeholder}.
	#   - regexp over header VALUES needs Caddy 2.6.2+. On an older 2.6 image it
	#     is a SILENT no-op (measured on 2.6.1): the config still validates, the
	#     request>uri rewrite and the header deletes work in both loggers, but
	#     Location / Refresh are logged as-is. The compose files pin a
	#     newer image; check `caddy version` if you run another one.
	#
	# This block covers the ACCESS logger only. A request whose upstream fails
	# (502) is written a second time, as an http.log.error.* line through the
	# default logger on stderr — `log default` in the global options at the top
	# of this file applies the same scrub there.
	#
	# Applying an edit to either block needs NO container recreate: the next
	# deploy.sh run re-renders ./Caddyfile and restarts caddy, which is enough.
	# Lines written before the change stay as they are until rotated out — see
	# README.md "Logs". Sibling vhosts imported at the bottom of this file
	# configure their own access logging and are not touched by this block; the
	# default logger is instance-wide, so their error lines get the whole scrub
	# of `log default` (see there), every `code` and `return_to` value included.
	log {
		output stdout
		format filter {
			wrap json
			fields {
				request>uri regexp `(/join/)[^/?#\s]+|(/beta-invites/)[^/?#\s]+(/preview)|([?&]invite=)[^&#\s]+|(/invite/)[^/?#\s]+|(/v1/invitations/)[A-Za-z0-9_-]{20,}|(%2[Ff]invite%2[Ff])[A-Za-z0-9_-]+|(kmc_oidc_(?:code|at|rt)_)[A-Za-z0-9_-]+|([?&]token=)[^&#\s]+|(/oauth/authorize/?\?)[^#\s]+|(/auth/(?:google|github)/callback/?\?)[^#\s]+|([?&]return_to=)(?:[^&#\s]*/oauth/authorize/?\?[^#\s]+|[^&#\s]+)|([?&]code=(?:kmc_oidc_code_)?)[^&#\s]+` `${1}${2}${4}${5}${6}${7}${8}${9}${10}${11}${12}${13}REDACTED${3}`
				resp_headers>Location regexp `(/join/)[^/?#\s]+|(/beta-invites/)[^/?#\s]+(/preview)|([?&]invite=)[^&#\s]+|(/invite/)[^/?#\s]+|(/v1/invitations/)[A-Za-z0-9_-]{20,}|(%2[Ff]invite%2[Ff])[A-Za-z0-9_-]+|(kmc_oidc_(?:code|at|rt)_)[A-Za-z0-9_-]+|([?&]token=)[^&#\s]+|(/oauth/authorize/?\?)[^#\s]+|(/auth/(?:google|github)/callback/?\?)[^#\s]+|([?&]return_to=)(?:[^&#\s]*/oauth/authorize/?\?[^#\s]+|[^&#\s]+)|([?&]code=(?:kmc_oidc_code_)?)[^&#\s]+` `${1}${2}${4}${5}${6}${7}${8}${9}${10}${11}${12}${13}REDACTED${3}`
				resp_headers>Refresh regexp `(/join/)[^/?#\s]+|(/beta-invites/)[^/?#\s]+(/preview)|([?&]invite=)[^&#\s]+|(/invite/)[^/?#\s]+|(/v1/invitations/)[A-Za-z0-9_-]{20,}|(%2[Ff]invite%2[Ff])[A-Za-z0-9_-]+|(kmc_oidc_(?:code|at|rt)_)[A-Za-z0-9_-]+|([?&]token=)[^&#\s]+|(/oauth/authorize/?\?)[^#\s]+|(/auth/(?:google|github)/callback/?\?)[^#\s]+|([?&]return_to=)(?:[^&#\s]*/oauth/authorize/?\?[^#\s]+|[^&#\s]+)|([?&]code=(?:kmc_oidc_code_)?)[^&#\s]+` `${1}${2}${4}${5}${6}${7}${8}${9}${10}${11}${12}${13}REDACTED${3}`
				request>headers>Referer delete
				request>headers>Cookie delete
				request>headers>Next-Router-State-Tree delete
				request>headers>Next-Url delete
				request>headers>X-Resource-Api-Key delete
				request>headers>Kagura-Visitor delete
			}
		}
	}
}

# =============================================================================
# Custom domains of public MCP endpoints (optional, off as shipped)
# =============================================================================
# The site below answers every TLS server name no other site claims. Its
# lines carry the public-mcp-domains marker together with the three
# on_demand_tls lines of the global options; enable and disable them together
# as README.md "Custom domains (optional)" describes, never one part alone.
#
#   - Certificates are obtained on demand, only for a name the API's
#     permission path allows (the `ask` line in the global options), with the
#     TLS-ALPN challenge on 443 (port 80 stays closed).
#   - A request is proxied only when its path is /mcp or /mcp/ AND its Host
#     equals the TLS server name of the connection. Everything else is 404
#     and reaches no upstream. The comparison sits in the same matcher as the
#     path, so no directive order can separate them.
#   - Cookie and Authorization are removed on the way up and Set-Cookie on
#     the way down; the client's Host is forwarded unchanged.
#   - No access log here: the main site's `log` block does not apply to this
#     site, and its lines would name customer hosts.
#
# deploy.sh reads the main site address from the first line that starts with
# a letter, so this site has to stay below the main site.
#public-mcp-domains# https:// {
#public-mcp-domains# 	tls {
#public-mcp-domains# 		on_demand
#public-mcp-domains# 		issuer acme {
#public-mcp-domains# 			disable_http_challenge
#public-mcp-domains# 		}
#public-mcp-domains# 	}
#public-mcp-domains# 	@mcp {
#public-mcp-domains# 		path /mcp /mcp/
#public-mcp-domains# 		expression {http.request.host} == {http.request.tls.server_name}
#public-mcp-domains# 	}
#public-mcp-domains# 	handle @mcp {
#public-mcp-domains# 		reverse_proxy ${API_UPSTREAM}:8080 {
#public-mcp-domains# 			header_up -Cookie
#public-mcp-domains# 			header_up -Authorization
#public-mcp-domains# 			header_down -Set-Cookie
#public-mcp-domains# 			flush_interval -1
#public-mcp-domains# 			transport http {
#public-mcp-domains# 				read_timeout 24h
#public-mcp-domains# 				write_timeout 24h
#public-mcp-domains# 			}
#public-mcp-domains# 		}
#public-mcp-domains# 	}
#public-mcp-domains# 	handle {
#public-mcp-domains# 		respond 404
#public-mcp-domains# 	}
#public-mcp-domains# }

# =============================================================================
# Extension point for sibling services (one-time, do not remove)
# =============================================================================
# Sibling services co-resident on this VM (e.g. a consumer worker's
# webhook receiver at aw.kagura-ai.com) plug their own top-level vhost blocks
# in here by dropping a `*.caddy` file into /opt/kagura-caddy-extra/ on the
# host. That directory is bind-mounted read-only into the caddy container
# (see docker-compose.prod.yml). This import sits at TOP LEVEL — outside the
# site block above — so imported files can define full vhost blocks of their
# own (e.g. `aw.kagura-ai.com { ... }`), not just snippets.
#
# Glob safety: Caddy tolerates this import matching zero files, so the initial
# (empty) state is valid. The literal path survives deploy.sh's envsubst, which
# uses an explicit allow-list (`envsubst '${API_UPSTREAM}'`) — no interpolation.
#
# Applying a NEW *.caddy file (or this mount on first rollout) takes more than
# `caddy reload` — see README.md "Caddy extension point" for the exact
# recreate-vs-reload procedure.
import /opt/kagura-caddy-extra/*.caddy
