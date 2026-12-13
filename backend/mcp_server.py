"""Serveur MCP intégré à l'application (pas de conteneur supplémentaire).

Deux points d'entrée, deux clés distinctes, derrière agentgateway :
  /mcp        outils « utilisateur »  (clé MCP_USER_KEY)  — lecture + planification des repas
  /mcp-admin  outils « admin »        (clé MCP_ADMIN_KEY) — fiches recettes, synchronisation, sauvegardes

Principes (voir inventaire_familial/backend/mcp_server.py, le pilote) :
- Fermé par défaut : clé absente = point d'entrée inexistant (404).
- La passerelle porte l'identité de l'humain et filtre les outils par personne ; l'application
  ne voit que « l'assistant MCP » (MCP_ACTOR_NAME) dans l'historique des repas.
- Les outils appellent les routes existantes (mêmes validations). Rien de destructif en masse :
  pas de suppression de recettes, de tags, d'ingrédients ni de membres de la famille.
"""
from __future__ import annotations

import hmac
import os
from contextlib import AsyncExitStack
from datetime import date, timedelta
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp, Receive, Scope, Send

from .auth import Actor

SERVER_NAME = "menu-hebdo"
USER_PATH = "/mcp"
ADMIN_PATH = "/mcp-admin"
SLOT_KINDS = ("recipe", "away", "hosting", "restaurant")
RECIPE_SOURCES = ("free", "mealie", "local")
MAX_RECIPES = 40
RECIPE_FIELDS = ("source", "id", "slug", "name", "tags", "liked_by", "is_weekend", "makes_lunch",
                 "prep_minutes", "total_count", "last_used")


def actor_name() -> str:
    return os.getenv("MCP_ACTOR_NAME", "Assistant IA (MCP)")


def mcp_actor() -> Actor:
    """Acteur transmis aux routes : permissions limitées à ce que les outils exposent."""
    return Actor(subject="service:mcp", email="", name=actor_name(), groups=[], roles=["mcp"],
                 permissions=["menu.read", "menu.edit", "settings.manage"])


def _main():
    from . import main  # import tardif : main importe ce module

    return main


def _iso(value: str) -> date:
    return date.fromisoformat(value)  # ValueError -> erreur d'outil lisible


def _monday(value: date) -> str:
    return (value - timedelta(days=value.weekday())).isoformat()


def _transport_security() -> TransportSecuritySettings:
    # La passerelle transmet « Host: mcp.kb87.net » : la protection DNS-rebinding du SDK
    # refuserait la requête. L'accès est protégé par la clé de portée (voir McpMiddleware).
    return TransportSecuritySettings(enable_dns_rebinding_protection=False)


def _new_server(name: str, instructions: str) -> FastMCP:
    return FastMCP(name, instructions=instructions, stateless_http=True, json_response=True,
                   transport_security=_transport_security())


USER_TOOLS: list = []
ADMIN_TOOLS: list = []
USER_INSTRUCTIONS = (
    "Menu hebdomadaire de la famille : un repas par jour. Dates AAAA-MM-JJ. Les recettes viennent de Mealie "
    "(source=mealie, avec slug) ou de la bibliothèque locale (source=local, avec id) ; un repas libre est source=free. "
    "Lire la semaine avant de modifier ; get_week_menu donne les ids de repas (slot) pour déplacer ou échanger."
)
ADMIN_INSTRUCTIONS = "Administration du menu hebdomadaire : fiches recettes, synchronisation Mealie, sauvegardes."


def user_tool(fn):
    USER_TOOLS.append(fn)
    return fn


def admin_tool(fn):
    ADMIN_TOOLS.append(fn)
    return fn


# --------------------------------------------------------------------------- utilisateur
@user_tool
def get_week_menu(any_date: str) -> dict[str, Any]:
    """Menu de la semaine qui contient cette date (lundi à dimanche) : repas, ids de repas, présence des enfants."""
    return _main().get_week(_monday(_iso(any_date)), mcp_actor())


@user_tool
def get_month_menu(year: int, month: int) -> dict[str, Any]:
    """Tous les repas planifiés d'un mois (1 à 12)."""
    if not 1 <= month <= 12 or not 2000 <= year <= 2100:
        raise ValueError("year ou month invalide")
    return _main().get_month(year, month, mcp_actor())


@user_tool
def search_recipes(query: str = "", limit: int = 20) -> dict[str, Any]:
    """Recettes (Mealie + locales) dont le nom contient le texte ; vide = les plus récentes. 40 max."""
    needle = query.strip().casefold()
    found = [r for r in _main()._cached_recipe_list(False) if needle in str(r.get("name", "")).casefold()]
    limit = max(1, min(limit, MAX_RECIPES))
    return {"count": len(found), "recipes": [{k: r.get(k) for k in RECIPE_FIELDS if k in r} for r in found[:limit]]}


@user_tool
def get_recipe_suggestions(for_date: str = "", limit: int = 8) -> dict[str, Any]:
    """Recettes favorites de la famille (12 dernières semaines), favorisées selon l'inventaire et qui est présent."""
    parsed = _iso(for_date).isoformat() if for_date else None
    result = _main().api_recipe_favorites(max(1, min(limit, 20)), parsed, mcp_actor())
    return {"recipes": [{k: r.get(k) for k in RECIPE_FIELDS if k in r} for r in result]}


@user_tool
def get_recipe_detail(mealie_slug: str) -> dict[str, Any]:
    """Détail d'une recette Mealie (ingrédients, étapes, score d'inventaire)."""
    return _main().api_mealie_recipe_detail(mealie_slug, mcp_actor())


@user_tool
def get_recent_meal_history(weeks: int = 12) -> dict[str, Any]:
    """Fréquence des recettes sur les N dernières semaines (1 à 52) pour éviter les répétitions."""
    return {"recipes": _main().api_frequency(max(1, min(weeks, 52)), mcp_actor())}


@user_tool
def list_meal_contexts() -> dict[str, Any]:
    """Restaurants, personnes et foyers connus (pour les repas à l'extérieur ou en invités)."""
    return {"contexts": _main().api_list_meal_contexts(None, False, mcp_actor())}


@user_tool
def list_sides() -> dict[str, Any]:
    """Accompagnements connus."""
    return {"sides": _main().api_list_sides(False, mcp_actor())}


# Écritures ciblées : réservées aux personnes autorisées par la passerelle.
@user_tool
def set_meal(
    slot_date: str,
    recipe_name: str,
    recipe_source: str = "free",
    mealie_slug: str | None = None,
    local_recipe_id: str | None = None,
    slot_kind: str = "recipe",
    context_id: str | None = None,
    notes: str = "",
    makes_lunch: bool = False,
) -> dict[str, Any]:
    """Planifie (ou remplace) le repas d'un jour. Pour Mealie : recipe_source=mealie + mealie_slug ; local :
    recipe_source=local + local_recipe_id ; sinon texte libre. slot_kind: recipe|away|hosting|restaurant
    (away/hosting/restaurant exigent context_id de list_meal_contexts)."""
    if recipe_source not in RECIPE_SOURCES or slot_kind not in SLOT_KINDS:
        raise ValueError("recipe_source ou slot_kind invalide")
    if recipe_source == "mealie" and not mealie_slug:
        raise ValueError("mealie_slug requis pour une recette Mealie")
    if recipe_source == "local" and not local_recipe_id:
        raise ValueError("local_recipe_id requis pour une recette locale")
    if len(recipe_name) > 200 or len(notes) > 500:
        raise ValueError("texte trop long")
    day = _iso(slot_date)
    body = {"slot_kind": slot_kind, "recipe_source": recipe_source, "recipe_name": recipe_name,
            "mealie_slug": mealie_slug, "local_recipe_id": local_recipe_id, "context_id": context_id,
            "notes": notes, "makes_lunch": makes_lunch}
    return _main().put_slot(_monday(day), day.isoformat(), body, mcp_actor())


@user_tool
def clear_meal(slot_date: str) -> dict[str, Any]:
    """Vide le repas d'un jour (l'historique des changements est conservé)."""
    day = _iso(slot_date)
    return _main().delete_slot(_monday(day), day.isoformat(), mcp_actor())


@user_tool
def swap_meals(slot_id_a: str, slot_id_b: str) -> dict[str, Any]:
    """Échange deux repas (ids de repas de get_week_menu)."""
    return _main().swap({"slot_id_a": slot_id_a, "slot_id_b": slot_id_b}, mcp_actor())


@user_tool
def move_meal(slot_id: str, new_date: str) -> dict[str, Any]:
    """Déplace un repas vers un autre jour."""
    return _main().move({"slot_id": slot_id, "new_date": _iso(new_date).isoformat()}, mcp_actor())


# --------------------------------------------------------------------------- admin
@admin_tool
def update_recipe_notes_and_flags(
    mealie_slug: str,
    is_weekend: bool | None = None,
    makes_lunch: bool | None = None,
    is_hidden: bool | None = None,
    notes: str | None = None,
    liked_by: list[str] | None = None,
) -> dict[str, Any]:
    """Métadonnées locales d'une recette Mealie (week-end, lunch, masquée, notes, qui l'aime). Ne touche pas Mealie."""
    if notes is not None and len(notes) > 1000:
        raise ValueError("notes trop longues")
    body = {k: v for k, v in {"is_weekend": is_weekend, "makes_lunch": makes_lunch, "is_hidden": is_hidden,
                              "notes": notes, "liked_by": liked_by}.items() if v is not None}
    if not body:
        raise ValueError("rien à modifier")
    return _main().api_update_mealie_meta(mealie_slug, body, mcp_actor())


@admin_tool
def refresh_mealie_and_presence_caches() -> dict[str, Any]:
    """Force le rafraîchissement des recettes Mealie et de la présence (sans attendre le cycle normal)."""
    return _main().api_sync_refresh(mcp_actor())


@admin_tool
def get_backup_status() -> dict[str, Any]:
    """État des sauvegardes (lecture seule)."""
    return _main().backup_status()


# --------------------------------------------------------------------------- transport + clé
class McpHub:
    """Serveurs MCP d'une instance d'application. Un gestionnaire de session ne démarre qu'une
    fois : on reconstruit les serveurs à chaque démarrage du lifespan (utile aussi aux tests)."""

    def __init__(self) -> None:
        self.user_app: ASGIApp | None = None
        self.admin_app: ASGIApp | None = None
        self._servers: list[FastMCP] = []

    def _build(self) -> None:
        user = _new_server(SERVER_NAME, USER_INSTRUCTIONS)
        for fn in USER_TOOLS:
            user.add_tool(fn)
        admin = _new_server(SERVER_NAME + "-admin", ADMIN_INSTRUCTIONS)
        for fn in ADMIN_TOOLS:
            admin.add_tool(fn)
        self._servers = [user, admin]
        self.user_app = user.streamable_http_app()
        self.admin_app = admin.streamable_http_app()

    async def __aenter__(self) -> "McpHub":
        self._build()
        self._stack = AsyncExitStack()
        await self._stack.__aenter__()
        for server in self._servers:
            await self._stack.enter_async_context(server.session_manager.run())
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._stack.__aexit__(*exc)
        self.user_app = self.admin_app = None


hub = McpHub()


class McpMiddleware:
    """Aiguille /mcp et /mcp-admin vers leur serveur, après contrôle de la clé de portée."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"].rstrip("/") or "/"
        if path == USER_PATH:
            target, env_name = hub.user_app, "MCP_USER_KEY"
        elif path == ADMIN_PATH:
            target, env_name = hub.admin_app, "MCP_ADMIN_KEY"
        else:
            await self.app(scope, receive, send)
            return
        expected = os.getenv(env_name, "")
        if not expected or target is None:
            await _reply(send, 404, b"Not found")
            return
        auth = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
        provided = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not (provided and hmac.compare_digest(provided.encode(), expected.encode())):
            await _reply(send, 401, b"Unauthorized", [(b"www-authenticate", b"Bearer")])
            return
        # Les deux serveurs exposent leur route interne sur « /mcp ».
        inner = dict(scope, path="/mcp", raw_path=b"/mcp")
        await target(inner, receive, send)


async def _reply(send: Send, status: int, body: bytes, headers: list[tuple[bytes, bytes]] | None = None) -> None:
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"text/plain"), *(headers or [])]})
    await send({"type": "http.response.body", "body": body})
