from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx


def build_http_client() -> httpx.AsyncClient:
    """The one client of the process. httpx sends back every cookie a site sets; this jar accepts none."""
    return httpx.AsyncClient(cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])))
