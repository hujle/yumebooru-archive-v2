"""Content-Security-Policy construction shared by the site middleware and routes.

The default policy is intentionally strict: no ``unsafe-eval`` /
``unsafe-inline`` for scripts, no third-party origins except the Cloudflare
Web Analytics/RUM beacon that the edge automatically injects
(``static.cloudflareinsights.com``).

The online-play page needs ``'wasm-unsafe-eval'`` in addition: the EasyRPG
player compiles a WebAssembly module, and browsers refuse
``WebAssembly.instantiate*`` under a nonce/hash-restricted ``script-src``
unless that token (or ``'unsafe-eval'``) is present. Routes that need it set
their own CSP header; the site middleware skips responses that already carry
one, so the strict default stays intact everywhere else.
"""

_CLOUDFLARE_INSIGHTS_SCRIPT_SRC = "https://static.cloudflareinsights.com"
_CLOUDFLARE_INSIGHTS_CONNECT_SRC = (
    "https://cloudflareinsights.com https://static.cloudflareinsights.com"
)


def site_csp(*, wasm: bool = False) -> str:
    script_src = f"'self' {_CLOUDFLARE_INSIGHTS_SCRIPT_SRC}"
    if wasm:
        script_src += " 'wasm-unsafe-eval'"
    return (
        "default-src 'self'; "
        f"script-src {script_src}; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "media-src 'self'; "
        "font-src 'self'; "
        f"connect-src 'self' {_CLOUDFLARE_INSIGHTS_CONNECT_SRC}; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    )