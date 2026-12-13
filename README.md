# menu_hebdo
## MCP intégré (2026-12-13)
`backend/mcp_server.py` expose deux serveurs MCP (streamable-http, sans état) dans l'application, comme cibles d'agentgateway (`mcp.kb87.net`) :
- `/mcp` (clé `MCP_USER_KEY`) : lecture (menu de la semaine/du mois, recherche et suggestions de recettes, historique) + planification (`set_meal`, `clear_meal`, `swap_meals`, `move_meal`). Les écritures passent par les routes existantes ; auteur « Assistant IA (MCP) ».
- `/mcp-admin` (clé `MCP_ADMIN_KEY`) : métadonnées de recettes, rafraîchissement des caches Mealie/présence, état des sauvegardes.
- Aucune suppression de recette, tag, ingrédient ou membre n'est exposée. Clés distinctes ; clé vide = 404. Qui voit quels outils : règles de la passerelle (par `sub` PocketID).
- `mcp<2` (la 2.x renomme FastMCP). Tests : `tests/test_mcp.py`.
