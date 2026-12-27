"""Real official MCP client smoke test over network, not direct tool invocation."""
import asyncio, argparse
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

async def main(base):
    local=base.startswith(("http://127.0.0.1:","http://localhost:"))
    # Cloud free-tier wake-up and network proxies can take longer than httpx's
    # default five-second timeout. MCP supplies its own streaming timeout.
    def factory(**kwargs):
        kwargs.setdefault("timeout",httpx.Timeout(60.0))
        return httpx.AsyncClient(trust_env=not local,**kwargs)
    async with factory() as http:
        token=(await http.post(base+"/api/eval/token",json={"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":300})).raise_for_status().json()["token"]
    async with streamablehttp_client(base+"/mcp",headers={"Authorization":"Bearer "+token},httpx_client_factory=factory) as (read,write,_):
        async with ClientSession(read,write) as session:
            await session.initialize()
            response=await session.list_tools()
            print("Tools:",[t.name for t in response.tools])
            result=await session.call_tool("search_restaurants",{"min_spice":4,"max_price":300,"max_eta_minutes":30})
            assert not result.isError,result
            data=result.structuredContent
            dish=data["dishes"][0]
            print("Match:",dish["id"],dish["name"],dish["price"],dish["eta_minutes"])
            added=await session.call_tool("add_to_cart",{"dish_id":dish["id"],"quantity":1})
            assert added.structuredContent["ok"],added
            preview=await session.call_tool("preview_order",{})
            assert preview.structuredContent["ok"],preview
            # This script is a synthetic test of confirmation semantics, not a real purchase.
            placed=await session.call_tool("place_order",{"confirmation_id":preview.structuredContent["confirmation_id"]})
            assert placed.structuredContent["ok"],placed
            order=placed.structuredContent["order_id"]
            print("Confirmed simulated order:",order)
            replay=await session.call_tool("place_order",{"confirmation_id":preview.structuredContent["confirmation_id"]})
            assert not replay.structuredContent["ok"],replay
            print("Replay correctly rejected. Real MCP connection passed.")

if __name__=="__main__":
    parser=argparse.ArgumentParser();parser.add_argument("--base-url",default="http://127.0.0.1:8000")
    asyncio.run(main(parser.parse_args().base_url))

