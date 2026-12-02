"""Analytics tags shared by every page Modelfit serves.

The Google tag (GTM container) must load once per page, immediately after <head>, before any other script: it is
inserted by `league.shell()` for the rendered pages and pasted literally into `web/*.html` for the static ones.
Sandboxed Showdown apps never get it: they run with no network, so the tag could never load.
"""

GOOGLE_TAG = (
    '<script async src="https://www.googletagmanager.com/gtm.js?id=GTM-P7Z494ZR"></script>\n'
    '<script>\n'
    '  window.dataLayer = window.dataLayer || [];\n'
    "  function gtag(){dataLayer.push(arguments);}\n"
    "  gtag('js', new Date());\n"
    '</script>'
)
