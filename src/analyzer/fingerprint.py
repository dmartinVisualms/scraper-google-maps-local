from __future__ import annotations

import logging
import re
from typing import Optional, Tuple
from urllib.parse import urlparse

LOGGER = logging.getLogger(__name__)

# Platform fingerprints: list of (platform_name, subcadena o expresión regular)
_PLATFORMS = [
    ("Shopify",      "cdn.shopify.com"),
    ("WooCommerce",  "woocommerce"),
    ("PrestaShop",   "prestashop"),
    # Velfix (plataforma ecommerce de Meigasoft) — antes de Magento para prioridad
    ("Velfix",       "velfix.es"),
    ("Velfix",       "meigasoft"),
    ("Velfix",       "vweb_web_configs"),
    ("Magento",      re.compile(r"(?<![A-Za-z])mage/|Magento")),  # sin letra delante: «image/png» no es Magento
    ("Squarespace",  "static.squarespace.com"),
    ("Wix",          "static.wixstatic.com"),
    ("Webflow",      "webflow.com"),
]

# Generic ecommerce indicators (case-insensitive)
_STORE_INDICATORS = [
    "add-to-cart",
    "addtocart",
    "/checkout",
    "/cart",
    "/carrito",
    "añadir al carrito",
    "agregar al carrito",
    "data-product-id",
]

# Dominios que no son la web propia del negocio: redes, mensajería, listas de enlaces,
# fichas de Google, marketplaces y directorios. Cuentan también sus subdominios.
_SOCIAL_DOMAINS = (
    "instagram.com", "facebook.com", "fb.com", "fb.me", "tiktok.com", "youtube.com", "youtu.be",
    "pinterest.com", "pinterest.es", "twitter.com", "x.com", "threads.net", "linkedin.com",
    "wa.me", "wa.link", "whatsapp.com", "t.me", "linktr.ee", "beacons.ai",
    "g.page", "google.com", "google.es", "googleadservices.com",
    "wallapop.com", "vinted.es", "milanuncios.com", "etsy.com",
    "bodas.net", "guiademalaga.net", "somostucomercio.com", "komerco.es", "serveisactius.cat",
)
# Un mismo dominio para negocios sin relación: cada URL es una web distinta.
_SHARED_HOSTS = ("sites.google.com", "bit.ly", "cutt.ly", "tinyurl.com", "goo.gl")


def _en_dominio(url: str, dominios: Tuple[str, ...]) -> bool:
    try:
        host = (urlparse(url if "//" in url else f"https://{url}").hostname or "").lower()
    except ValueError:
        return False
    return any(host == d or host.endswith("." + d) for d in dominios)


def is_social_url(url: str) -> bool:
    """True si la URL no es una web propia (red social, WhatsApp, directorio…): no se analiza."""
    return _en_dominio(url, _SOCIAL_DOMAINS) and not is_shared_host(url)


def is_shared_host(url: str) -> bool:
    """True si el dominio lo comparten negocios sin relación (acortadores, Google Sites)."""
    return _en_dominio(url, _SHARED_HOSTS)


def detect_platform(html: str) -> Tuple[bool, Optional[str]]:
    """Analiza HTML para determinar si es tienda online y qué plataforma usa.

    Returns:
        (is_store, platform) where platform is None if not a store,
        the platform name if known, or "Desconocida" if store but unknown platform.
    """
    for platform_name, signature in _PLATFORMS:
        if signature.search(html) if hasattr(signature, "search") else signature in html:
            return (True, platform_name)

    html_lower = html.lower()
    for indicator in _STORE_INDICATORS:
        if indicator in html_lower:
            return (True, "Desconocida")

    return (False, None)


async def fetch_page(url: str, timeout_s: int = 10) -> Optional[str]:
    """Descarga el HTML de una URL. Devuelve None en caso de error."""
    import aiohttp
    headers = {"User-Agent": "Mozilla/5.0 (compatible; GoogleMaps-Scraper-Analyzer/1.0)"}
    try:
        timeout = aiohttp.ClientTimeout(total=timeout_s)
        async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
            # ssl=False: many small business sites have expired/self-signed certs;
            # fingerprinting does not transmit sensitive data so the risk is acceptable.
            async with session.get(url, allow_redirects=True, ssl=False) as resp:
                if resp.status >= 400:
                    LOGGER.warning("HTTP %d para %s", resp.status, url)
                    return None
                return await resp.text(errors="replace")
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Error fetching %s: %s", url, exc)
        return None
