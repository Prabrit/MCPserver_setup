import os
import json
import asyncio
import logging
import websockets
from aiohttp import web
from fastmcp import Client
from unified_server import mcp

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("xiaozhi-bridge")

MCP_ENDPOINT = os.getenv("MCP_ENDPOINT", "").strip()
SINRIC_APP_KEY = os.getenv("SINRIC_APP_KEY", "").strip()
SINRIC_APP_SECRET = os.getenv("SINRIC_APP_SECRET", "").strip()
SINRIC_ROOM_LIGHT_ID = os.getenv("SINRIC_ROOM_LIGHT_ID", "6b1393ea9ea140585cd62f6f").strip()


# 1. Lightweight HTTP Health Server (required by Render Web Services)
async def start_health_server():
    app = web.Application()
    app.router.add_get("/", lambda _: web.Response(text="XiaoZhi MCP Bridge Online"))
    app.router.add_get("/health", lambda _: web.Response(text="OK"))
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info(f"Health server listening on port {port}")


# 2. Keep virtual Room Light Online in Sinric Pro so Google Home Automation fires
async def keep_sinric_virtual_light_online():
    if not (SINRIC_APP_KEY and SINRIC_APP_SECRET and SINRIC_ROOM_LIGHT_ID):
        logger.warning("Sinric App Key/Secret missing; virtual light keep-alive disabled.")
        return
    try:
        from sinricpro import SinricPro, SinricProLight, SinricProConfig

        light = SinricProLight(SINRIC_ROOM_LIGHT_ID)

        async def on_power_state(device_id: str, state: bool) -> bool:
            logger.info(f"Sinric virtual light ({device_id}) power state -> {state}")
            return True

        light.on_power_state(on_power_state)

        config = SinricProConfig(
            app_key=SINRIC_APP_KEY,
            app_secret=SINRIC_APP_SECRET,
            local_control=False,
            debug=True,
        )

        try:
            client = SinricPro(config, devices=[light])
        except TypeError:
            client = SinricPro()
            logger.error(f"SinricPro methods: {[m for m in dir(client) if not m.startswith('_')]}")
            return

        logger.info("Starting Sinric Pro virtual client for Room Light...")
        await client.connect()
    except Exception as e:
        logger.exception(f"Sinric Pro virtual client error: {e}")
# 3. XiaoZhi Cloud WebSocket <-> FastMCP Bridge
async def run_xiaozhi_mcp_bridge():
    if not MCP_ENDPOINT:
        logger.error("MCP_ENDPOINT is missing! Set it in Render Environment Variables.")
        return

    while True:
        try:
            logger.info("Connecting to XiaoZhi MCP Endpoint...")
            async with websockets.connect(MCP_ENDPOINT, ping_interval=20, ping_timeout=20) as ws:
                logger.info("Connected to XiaoZhi Cloud!")
                async with Client(mcp) as mcp_client:
                    async for raw_msg in ws:
                        try:
                            req = json.loads(raw_msg)
                        except json.JSONDecodeError:
                            continue

                        req_id = req.get("id")
                        method = req.get("method")
                        params = req.get("params") or {}

                        if method == "initialize":
                            resp = {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "result": {
                                    "protocolVersion": "2024-11-05",
                                    "capabilities": {"tools": {}},
                                    "serverInfo": {"name": "XiaoZhiUnifiedServer", "version": "1.0.0"},
                                },
                            }
                            await ws.send(json.dumps(resp))

                        elif method == "notifications/initialized":
                            logger.info("XiaoZhi MCP handshake initialized.")

                        elif method == "tools/list":
                            tools = await mcp_client.list_tools()
                            tool_list = [
                                {
                                    "name": t.name,
                                    "description": t.description or "",
                                    "inputSchema": t.inputSchema,
                                }
                                for t in tools
                            ]
                            await ws.send(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"tools": tool_list}}))
                            logger.info(f"Registered {len(tool_list)} tools with XiaoZhi.")

                        elif method == "tools/call":
                            tool_name = params.get("name")
                            tool_args = params.get("arguments") or {}
                            logger.info(f"Executing tool: {tool_name}({tool_args})")
                            try:
                                call_res = await mcp_client.call_tool(tool_name, tool_args)
                                text_out = "\n".join(
                                    c.text for c in call_res.content if hasattr(c, "text")
                                ) or str(call_res.data)
                                result_payload = {"content": [{"type": "text", "text": text_out}], "isError": False}
                            except Exception as tool_err:
                                result_payload = {
                                    "content": [{"type": "text", "text": f"Tool error: {tool_err}"}],
                                    "isError": True,
                                }
                            await ws.send(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result_payload}))

                        elif method == "ping" and req_id is not None:
                            await ws.send(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {}}))

        except Exception as exc:
            logger.warning(f"XiaoZhi WebSocket disconnected ({exc}). Reconnecting in 5 seconds...")
            await asyncio.sleep(5)


async def main():
    await start_health_server()
    await asyncio.gather(
        run_xiaozhi_mcp_bridge(),
        keep_sinric_virtual_light_online(),
    )


if __name__ == "__main__":
    asyncio.run(main())
