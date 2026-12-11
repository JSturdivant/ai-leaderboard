"""Analytics shared by every page LOM serves.

Every page loads `/assets/analytics.js` (a tiny script the server writes from settings): with a Google Tag Manager
container configured (LOM_GTM_ID; cloud mode defaults to the production container) it starts the dataLayer and
loads GTM, and the Content-Security-Policy allows Google's tag and measurement hosts; without one the script is empty
and the policy stays 'self'-only. Inline scripts are never used, so the strict CSP is kept.
Sandboxed Showdown apps never get it: they run with no network.
"""

from . import settings

DEFAULT_GTM_ID = "GTM-P7Z494ZR"
TAG = '<script src="/assets/analytics.js" async></script>'
GOOGLE_TAG = TAG  # the old name, still imported by league.shell()

GTM_SCRIPT_HOSTS = "https://www.googletagmanager.com"
GTM_CONNECT_HOSTS = "https://www.googletagmanager.com https://*.google-analytics.com https://*.analytics.google.com"
GTM_IMG_HOSTS = "https://www.googletagmanager.com https://*.google-analytics.com"


def gtm_id():
    s = settings.get()
    gid = s.gtm_id
    if gid.lower() in ("off", "none", "0", "false"):
        return ""
    if not gid and s.cloud:
        return DEFAULT_GTM_ID
    return gid if all(c.isalnum() or c == "-" for c in gid) else ""


def script():
    gid = gtm_id()
    if not gid:
        return "/* analytics off */\n"
    # never on a page whose URL (or the page it came from) carries a one-time secret: page views report the full URL,
    # and password-reset, verification and invitation links put their token in the query string
    return ("(function(){var t=/[?&](token|code)=/i;"
            "if(t.test(location.search)||t.test(document.referrer||''))return;"
            "window.dataLayer=window.dataLayer||[];"
            "window.dataLayer.push({'gtm.start':Date.now(),event:'gtm.js'});"
            "var s=document.createElement('script');s.async=true;"
            f"s.src='https://www.googletagmanager.com/gtm.js?id={gid}';"
            "document.head.appendChild(s);})();\n")


def csp(base):
    """The page CSP with Google's hosts added when analytics is on."""
    if not gtm_id():
        return base
    return (base.replace("script-src 'self'", f"script-src 'self' {GTM_SCRIPT_HOSTS}", 1)
                .replace("connect-src 'self'", f"connect-src 'self' {GTM_CONNECT_HOSTS}", 1)
                .replace("img-src 'self' data:", f"img-src 'self' data: {GTM_IMG_HOSTS}", 1))
