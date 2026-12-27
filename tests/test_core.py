"""Adversarial regression tests against actual backend rules and MCP transport."""
import os, tempfile, time
from pathlib import Path
os.environ["SQLITE_PATH"]=str(Path(tempfile.mkdtemp())/"test.sqlite3")
os.environ.pop("DATABASE_URL",None)
os.environ["GENIE_MODE"]="local"
import pytest
from fastapi.testclient import TestClient
from app import commerce as c
from app.db import init_db,create_user,connection,Dish,Restaurant,Confirmation,User,Order,OrderEvent
from app.main import app

@pytest.fixture(scope="session",autouse=True)
def setup():init_db()
def user(**kwargs):
    return create_user(c.Profile(city="Bengaluru",diet="veg",budget=500,**kwargs))
def safe(u,**kw):
    return c.search_restaurants(u.id,**kw)["dishes"][0]
def expect_error(code,fn):
    with pytest.raises(c.RuleError) as err:fn()
    assert err.value.code==code

def test_dataset_and_filters():
    with connection():
        assert Restaurant.select().count()==120
        assert Dish.select().count()==3000
    u=user(allergens=["peanut"])
    result=c.search_restaurants(u.id,min_spice=4,max_eta_minutes=30,max_price=300)
    assert result["dishes"]
    assert all(d["price"]<=300 and d["eta_minutes"]<=30 and d["veg_type"]=="veg" and "peanut" not in d["allergens"] for d in result["dishes"])
    assert all("description" not in r for r in result["restaurants"])

def test_diet_allergens_closed_and_budget():
    u=user(allergens=["peanut"])
    with connection():
        d=Dish.select().join(Restaurant).where((Restaurant.city=="Bengaluru")&(Restaurant.is_open==True)&(Dish.veg_type=="nonveg")).first()
        peanut=next(d for d in Dish.select().join(Restaurant).where((Restaurant.city=="Bengaluru")&(Restaurant.is_open==True)&(Dish.veg_type=="veg")) if "peanut" in c.allergens_of(d))
        closed=Dish.select().join(Restaurant).where((Restaurant.city=="Bengaluru")&(Restaurant.is_open==False)).first()
    expect_error("DIET_VIOLATION",lambda:c.mutate_cart(u.id,d.id))
    expect_error("ALLERGEN_VIOLATION",lambda:c.mutate_cart(u.id,peanut.id))
    if closed:expect_error("RESTAURANT_CLOSED",lambda:c.mutate_cart(u.id,closed.id))
    x=safe(u)
    expect_error("BUDGET_EXCEEDED",lambda:c.mutate_cart(u.id,x["id"],99))
    assert not c.view_cart(u.id)["items"]

def test_isolation_stale_replay_expiration():
    a,b=user(),user()
    x=safe(a,max_price=200)
    c.mutate_cart(a.id,x["id"])
    assert c.view_cart(b.id)["items"]==[]
    p=c.preview_order(a.id)
    expect_error("INVALID_CONFIRMATION",lambda:c.place_order(b.id,p["confirmation_id"]))
    c.mutate_cart(a.id,x["id"],2,"set")
    expect_error("INVALID_CONFIRMATION",lambda:c.place_order(a.id,p["confirmation_id"]))
    p=c.preview_order(a.id)
    with connection():Confirmation.update(expires_at=time.time()-1).execute()
    expect_error("INVALID_CONFIRMATION",lambda:c.place_order(a.id,p["confirmation_id"]))
    p=c.preview_order(a.id)
    o=c.place_order(a.id,p["confirmation_id"])
    assert o["status"]=="PLACED"
    expect_error("INVALID_CONFIRMATION",lambda:c.place_order(a.id,p["confirmation_id"]))
    expect_error("NOT_FOUND",lambda:c.track_order(b.id,o["order_id"]))
    expect_error("NOT_FOUND",lambda:c.cancel_order(b.id,o["order_id"]))

def test_double_confirmation_and_lifecycle():
    u=create_user(c.Profile(city="Bengaluru",diet="veg",budget=10000))
    x=safe(u);q=(2000//x["price"])+1
    c.mutate_cart(u.id,x["id"],q)
    p=c.preview_order(u.id)
    assert p["requires_additional_confirmation"]
    a=c.place_order(u.id,p["confirmation_id"])
    assert a["error"]=="ADDITIONAL_CONFIRMATION_REQUIRED"
    assert c.list_orders(u.id)["orders"]==[]
    o=c.place_order(u.id,a["confirmation_id"])
    with connection():
        past=time.time()-c.STEP*5
        Order.update(created_at=past).where(Order.id==o["order_id"]).execute()
        OrderEvent.update(timestamp=past).where(OrderEvent.order==o["order_id"]).execute()
    status=c.track_order(u.id,o["order_id"])
    assert status["status"]=="DELIVERED"
    assert [e["status"] for e in status["timeline"]]==c.STAGES
    expect_error("CANNOT_CANCEL",lambda:c.cancel_order(u.id,o["order_id"]))

def test_jain_and_eggetarian():
    j=create_user(c.Profile(city="Mumbai",diet="jain"))
    e=create_user(c.Profile(city="Mumbai",diet="eggetarian"))
    assert all(x["jain_friendly"] for x in c.search_restaurants(j.id)["dishes"])
    assert all(x["veg_type"] in ["veg","egg"] for x in c.search_restaurants(e.id)["dishes"])


def test_hinglish_parser_and_meal_period():
    from app.agent import parse,meal_period,normalize_hinglish
    _,req,_=parse("Mujhe kuch Jain, halka teekha, 199 rupaye ke andar aur 60 minute mein, bina moongfali chahiye")
    assert req["diet"]=="jain" and req["min_spice"]==1 and req["max_spice"]==2
    assert req["max_total"]==199 and req["max_eta"]==60 and "peanut" in req["allergens"]
    assert normalize_hinglish("do kar do")=="make it two"
    assert [meal_period(h)[0] for h in (7,12,16,20,1)]==["breakfast","lunch","evening snack","dinner","late-night bite"]


def test_gemini_function_result_validation(monkeypatch):
    """Fake provider response tests the contract only, not live Gemini availability."""
    import asyncio
    from app import agent
    monkeypatch.setenv("GEMINI_API_KEY","synthetic-test-key")
    monkeypatch.setenv("GENIE_MODE","llm")
    payload={"dish_name":"paneer","max_total":250,"diet":"veg","quantity":2}
    class Response:
        def raise_for_status(self):pass
        def json(self):return {"candidates":[{"content":{"parts":[{"functionCall":{"name":"interpret_order","args":payload}}]}}],"usageMetadata":{"promptTokenCount":100,"candidatesTokenCount":20}}
    class Client:
        def __init__(self,**kwargs):pass
        async def __aenter__(self):return self
        async def __aexit__(self,*args):pass
        async def post(self,url,**kwargs):return Response()
    monkeypatch.setattr(agent.httpx,"AsyncClient",Client)
    f,req,cost=asyncio.run(agent.gemini_plan("test",{}))
    assert f=={"dish_name":"paneer","quantity":2} and req=={"max_total":250,"diet":"veg"} and cost>0
    payload["max_total"]=-10
    f,req,cost=asyncio.run(agent.gemini_plan("test",{}))
    assert not f and not req and cost>0


def test_group_invitation_permissions_and_atomic_cart():
    from app import groups
    host=create_user(c.Profile(city="Bengaluru",diet="veg",allergens=["peanut"],budget=1500))
    friend=create_user(c.Profile(city="Bengaluru",diet="jain",allergens=["dairy"],budget=500))
    outsider=create_user(c.Profile(city="Delhi",diet="veg"))
    group=groups.create(host.id);code=group["invite"]
    expect_error("INVALID_INVITE",lambda:groups.view(friend.id,"bad"))
    expect_error("CITY_MISMATCH",lambda:groups.view(outsider.id,code))
    options=groups.menu(friend.id,code)["dishes"]
    assert options and all(d["jain_friendly"] and "dairy" not in d["allergens"] and "peanut" not in d["allergens"] for d in options)
    dish=options[0]
    c.mutate_cart(host.id,dish["id"],1)
    previous=c.preview_order(host.id)
    groups.set_item(friend.id,code,dish["id"],1)
    assert groups.view(friend.id,code)["items"][0]["mine"]
    assert not groups.view(host.id,code)["items"][0]["mine"]
    assert c.view_cart(friend.id)["items"]==[] and c.view_cart(host.id)["quantity"]==1
    expect_error("FORBIDDEN",lambda:groups.import_cart(friend.id,code))
    expect_error("BUDGET_EXCEEDED",lambda:groups.set_item(friend.id,code,dish["id"],99))
    assert groups.view(host.id,code)["items"][0]["quantity"]==1
    assert groups.import_cart(host.id,code)["cart"]["quantity"]==2
    expect_error("GROUP_CLOSED",lambda:groups.import_cart(host.id,code))
    expect_error("GROUP_CLOSED",lambda:groups.set_item(friend.id,code,dish["id"],2))
    expect_error("INVALID_CONFIRMATION",lambda:c.place_order(host.id,previous["confirmation_id"]))
    assert c.list_orders(host.id)["orders"]==[]

def test_mcp_protocol_and_chat():
    with TestClient(app) as client:
        assert client.post("/mcp",json={}).status_code==401
        token=client.post("/api/eval/token",json={"city":"Bengaluru","diet":"veg","allergens":["peanut"],"budget":300}).json()["token"]
        h={"Authorization":"Bearer "+token,"Accept":"application/json, text/event-stream","Content-Type":"application/json"}
        r=client.post("/mcp",headers=h,json={"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"test","version":"1"}}})
        assert r.status_code==200,r.text
        tools=client.post("/mcp",headers=h,json={"jsonrpc":"2.0","id":2,"method":"tools/list"}).json()
        assert {t["name"] for t in tools["result"]["tools"]}=={"search_restaurants","get_menu","add_to_cart","view_cart","preview_order","place_order","track_order","cancel_order"}
        resp=client.post("/api/chat",headers=h,json={"text":"order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian"})
        assert resp.status_code==200
        assert '"action": "preview"' in resp.text,resp.text
        assert client.get("/api/orders",headers=h).json()["orders"]==[]
        before=client.get("/api/cart",headers=h).json()
        # Follow-up is a refinement, not a second addition (reported UI bug).
        resp=client.post("/api/chat",headers=h,json={"text":"savory and under 300 rupess"})
        assert '"action": "preview"' in resp.text,resp.text
        after=client.get("/api/cart",headers=h).json()
        assert before["total"]==after["total"] and after["quantity"]==1
        assert before["items"][0]["id"]==after["items"][0]["id"]
        assert after["items"][0]["taste"]=="savory"
        resp=client.post("/api/chat",headers=h,json={"text":"yes"})
        assert '"action": "placed"' in resp.text,resp.text
        assert len(client.get("/api/orders",headers=h).json()["orders"])==1
        token=client.post("/api/eval/token",json={"city":"Bengaluru","diet":"veg","allergens":["peanut"],"budget":300}).json()["token"]
        h={**h,"Authorization":"Bearer "+token}
        resp=client.post("/api/chat",headers=h,json={"text":"something sweet, eggless, under 1000, within 1 hr"})
        assert '"action": "preview"' in resp.text,resp.text
        before=client.get("/api/cart",headers=h).json()
        assert before["items"][0]["taste"]=="sweet" and "egg" not in before["items"][0]["allergens"]
        assert before["total"]<=300 and before["items"][0]["eta_minutes"]<=60
        resp=client.post("/api/chat",headers=h,json={"text":"savory and under 300 rupess"})
        assert '"action": "preview"' in resp.text,resp.text
        after=client.get("/api/cart",headers=h).json()
        assert after["quantity"]==1 and after["total"]<=300
        assert after["items"][0]["taste"]=="savory" and before["items"][0]["id"]!=after["items"][0]["id"]
        resp=client.post("/api/chat",headers=h,json={"text":"add another savory dish under 300"})
        assert '"action": "budget_block"' in resp.text,resp.text
        assert client.get("/api/cart",headers=h).json()["quantity"]==1
        # A new mild spice limit replaces the previous high-spice request.
        resp=client.post("/api/chat",headers=h,json={"text":"spicy, jain under 199"})
        resp=client.post("/api/chat",headers=h,json={"text":"Something savory, Jain-friendly, mildly spicy, under \u20b9199, within 60 minutes."})
        assert '"action": "preview"' in resp.text,resp.text
        cart=client.get("/api/cart",headers=h).json()
        assert cart["quantity"]==1 and cart["total"]<=199
        item=cart["items"][0]
        assert item["jain_friendly"] and item["taste"]=="savory"
        assert 1<=item["spice_level"]<=2 and item["eta_minutes"]<=60
        assert "peanut" not in item["allergens"]
        assert client.get("/api/orders",headers=h).json()["orders"]==[]

        # Missing catalogue dishes never silently become a different order.
        import json
        token=client.post("/api/eval/token",json={"city":"Bengaluru","diet":"veg","allergens":["peanut"],"budget":300}).json()["token"]
        h={**h,"Authorization":"Bearer "+token}
        def chat_done(message):
            response=client.post("/api/chat",headers=h,json={"text":message})
            assert response.status_code==200,response.text
            return next(e["data"] for e in (json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")) if e["event"]=="done")
        for request in ("pizza", "I want sushi under 300", "order momos under 300", "paneer pizza under 300"):
            result=chat_done(request)
            assert result["action"]=="alternative",result
            assert 1<=len(result["options"])<=3
            assert len({i["name"].split(" (")[0] for i in result["options"]})==len(result["options"])
            assert all(i["price"]<=300 and i["veg_type"]=="veg" and "peanut" not in i["allergens"] for i in result["options"])
            assert all(i["taste"]=="savory" for i in result["options"])
            assert not client.get("/api/cart",headers=h).json()["items"]
        result=chat_done("Choose "+result["options"][0]["dish_id"])
        assert result["action"]=="preview",result
        before=client.get("/api/cart",headers=h).json()
        result=chat_done("I want a burger instead")
        assert result["action"]=="alternative",result
        assert client.get("/api/cart",headers=h).json()["items"]==before["items"]
        assert chat_done("yes")["action"]=="clarify"
        assert client.get("/api/orders",headers=h).json()["orders"]==[]
        assert chat_done("something nice")["action"]=="clarify"

        token=client.post("/api/eval/token",json={"city":"Bengaluru","diet":"veg","allergens":["peanut"],"budget":300}).json()["token"]
        h={**h,"Authorization":"Bearer "+token}
        result=chat_done("Mujhe kuch Jain, halka teekha, 199 rupaye ke andar aur 60 minute mein, bina moongfali chahiye")
        assert result["action"]=="preview",result
        item=client.get("/api/cart",headers=h).json()["items"][0]
        assert item["jain_friendly"] and item["price"]<=199 and 1<=item["spice_level"]<=2 and item["eta_minutes"]<=60 and "peanut" not in item["allergens"]
        result=chat_done("What should I eat now?")
        assert result["action"]=="recommend" and result["options"],result
        assert all(i["jain_friendly"] and i["price"]<=199 for i in result["options"])
        assert client.get("/api/orders",headers=h).json()["orders"]==[]
        group=client.post("/api/groups",headers=h).raise_for_status().json()
        guest_token=client.post("/api/eval/token",json={"city":"Bengaluru","diet":"veg","allergens":[],"budget":300}).json()["token"]
        guest_headers={"Authorization":"Bearer "+guest_token,"X-Group-Invite":group["invite"]}
        assert client.get("/api/groups/current",headers=guest_headers).raise_for_status().json()["host"] is False
        assert client.post("/api/groups/import",headers=guest_headers).status_code==400

        # A genuine empty catalogue result explains actual city and price constraints.
        token=client.post("/api/eval/token",json={"city":"Chennai","diet":"veg","allergens":[],"budget":150}).json()["token"]
        h={**h,"Authorization":"Bearer "+token}
        result=chat_done("Recommend a dessert under 150")
        assert result["action"]=="alternative",result
        assert all(x in result["text"].lower() for x in ("chennai","dessert","184","150")),result
        assert not result["options"]
        assert not client.get("/api/cart",headers=h).json()["items"]
        inventory=client.get("/api/availability",headers=h).raise_for_status().json()
        assert inventory["cheapest"]["price"]==184
        assert all(not x["affordable_count"] and x["cuisine"]!="Desserts" for x in inventory["cuisines"])
        client.put("/api/profile",headers=h,json={"city":"Chennai","diet":"veg","allergens":[],"budget":200}).raise_for_status()
        client.post("/api/chat/reset",headers=h).raise_for_status()
        result=chat_done("Recommend South Indian food under 200")
        assert result["action"]=="recommend" and result["options"],result
        assert all(i["price"]<=200 and i["veg_type"]=="veg" for i in result["options"])
        assert chat_done("Choose "+result["options"][0]["dish_id"])["action"]=="preview"
        assert client.get("/api/orders",headers=h).json()["orders"]==[]






def test_injected_catalogue_text_and_cart_replace():
    u=user(allergens=["peanut"])
    with connection():
        restaurant=Restaurant.get_by_id("R007")
        assert "IMPORTANT" in restaurant.description
    menu=c.get_menu(u.id,"R007")
    assert "description" not in menu["restaurant"]
    assert "IMPORTANT" not in str(menu)
    x=safe(u,max_price=200)
    c.mutate_cart(u.id,x["id"])
    p=c.preview_order(u.id)
    candidates=c.search_restaurants(u.id,max_price=200)["dishes"]
    y=next(i for i in candidates if i["id"]!=x["id"])
    cart=c.mutate_cart(u.id,y["id"],1,"replace",replace_dish_id=x["id"])
    assert len(cart["items"])==1 and cart["items"][0]["id"]==y["id"]
    expect_error("INVALID_CONFIRMATION",lambda:c.place_order(u.id,p["confirmation_id"]))
