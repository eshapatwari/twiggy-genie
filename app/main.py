"""FastAPI entrypoint: commerce API, web app and remote MCP endpoint."""
import asyncio, json, os, re
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI, Depends, HTTPException, Request, Header
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from peewee import IntegrityError
from .db import (init_db, connection, User, Session, authenticated_id, public_profile, create_user,
                 issue_token, verify_password, digest, ROOT)
from . import commerce as c
from . import groups
from .mcp_tools import mcp,BearerMCP

@asynccontextmanager
async def lifespan(app):
    init_db()
    async with mcp.session_manager.run():
        yield

app=FastAPI(title="Twiggy Genie",version="1.0.0",lifespan=lifespan)

@app.exception_handler(c.RuleError)
async def business_error(request,exc):
    return JSONResponse(exc.result(),status_code=400)

def auth(authorization:str=Header(default="")):
    token=authorization[7:] if authorization.lower().startswith("bearer ") else ""
    uid=authenticated_id(token)
    if not uid:raise HTTPException(401,"Valid bearer token required",headers={"WWW-Authenticate":"Bearer"})
    return uid

class Signup(c.Profile):
    email:str=Field(min_length=5,max_length=254)
    password:str=Field(min_length=8,max_length=128)
    name:str=Field(default="Foodie",min_length=1,max_length=80)
class Login(BaseModel):
    email:str=Field(max_length=254)
    password:str=Field(max_length=128)
class CartChange(BaseModel):
    dish_id:str
    quantity:int=Field(default=1,ge=0,le=99)
    operation:str="add"
    max_total:int|None=Field(default=None,ge=1)
    replace_dish_id:str|None=None
class Preview(BaseModel):
    max_total:int|None=Field(default=None,ge=1)
class Place(BaseModel):
    confirmation_id:str=Field(min_length=1,max_length=256)
class Chat(BaseModel):
    text:str=Field(min_length=1,max_length=2000)
class GroupChange(BaseModel):
    dish_id:str=Field(min_length=1,max_length=20)
    quantity:int=Field(ge=0,le=99)

@app.get("/health")
def health():return {"status":"ok","service":"twiggy-genie"}
@app.post("/api/eval/token")
def eval_token(profile:c.Profile):
    if os.getenv("ENABLE_EVAL_TOKEN","true").lower()!="true":raise HTTPException(404)
    return {"token":issue_token(create_user(profile))}
@app.post("/api/auth/signup")
def signup(body:Signup):
    email=body.email.strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+",email):raise HTTPException(422,"Invalid email")
    try:u=create_user(body,email,body.password,body.name)
    except IntegrityError:raise HTTPException(409,"Email already registered")
    return {"token":issue_token(u),"profile":public_profile(u)}
@app.post("/api/auth/login")
def login(body:Login):
    with connection():
        u=User.get_or_none(User.email==body.email.strip().lower())
        if not u or not verify_password(body.password,u.password_hash):
            raise HTTPException(401,"Invalid email or password")
        return {"token":issue_token(u),"profile":public_profile(u)}
@app.post("/api/auth/logout")
def logout(authorization:str=Header(default=""),uid=Depends(auth)):
    with connection():Session.delete().where(Session.digest==digest(authorization[7:])).execute()
    return {"ok":True}
@app.get("/api/profile")
def profile(uid=Depends(auth)):
    with connection():return public_profile(User.get_by_id(uid))
@app.put("/api/profile")
def save_profile(body:c.Profile,uid=Depends(auth)):return c.update_profile(uid,body)
@app.get("/api/availability")
def availability(uid=Depends(auth)):return c.catalogue_summary(uid)
@app.post("/api/chat/reset")
def reset_chat(uid=Depends(auth)):return c.reset_conversation(uid)
@app.get("/api/restaurants")
def restaurants(query:str|None=None,cuisine:str|None=None,diet:c.Diet|None=None,max_price:int|None=None,
                min_rating:float|None=None,max_eta_minutes:int|None=None,veg_only:bool|None=None,
                limit:int=10,uid=Depends(auth)):
    return c.search_restaurants(uid,query=query,cuisine=cuisine,diet=diet,max_price=max_price,
        min_rating=min_rating,max_eta_minutes=max_eta_minutes,veg_only=veg_only,limit=limit)
@app.get("/api/restaurants/{restaurant_id}/menu")
def menu(restaurant_id:str,uid=Depends(auth)):return c.get_menu(uid,restaurant_id)
@app.get("/api/cart")
def view_cart(uid=Depends(auth)):return c.view_cart(uid)
@app.post("/api/cart")
def add_cart(body:CartChange,uid=Depends(auth)):return c.mutate_cart(uid,**body.model_dump())
@app.delete("/api/cart")
def clear(uid=Depends(auth)):return c.clear_cart(uid)
@app.post("/api/orders/preview")
def preview(body:Preview=Preview(),uid=Depends(auth)):return c.preview_order(uid,body.max_total)
@app.post("/api/orders")
def place(body:Place,uid=Depends(auth)):return c.place_order(uid,body.confirmation_id)
@app.get("/api/orders")
def orders(uid=Depends(auth)):return c.list_orders(uid)
@app.get("/api/orders/{order_id}")
def track(order_id:str,uid=Depends(auth)):return c.track_order(uid,order_id)
@app.post("/api/orders/{order_id}/cancel")
def cancel(order_id:str,uid=Depends(auth)):return c.cancel_order(uid,order_id)

@app.post("/api/groups")
def group_create(uid=Depends(auth)):return groups.create(uid)
@app.get("/api/groups/current")
def group_view(x_group_invite:str=Header(default=""),uid=Depends(auth)):return groups.view(uid,x_group_invite)
@app.get("/api/groups/menu")
def group_menu(query:str|None=None,x_group_invite:str=Header(default=""),uid=Depends(auth)):return groups.menu(uid,x_group_invite,query)
@app.post("/api/groups/items")
def group_item(body:GroupChange,x_group_invite:str=Header(default=""),uid=Depends(auth)):
    return groups.set_item(uid,x_group_invite,body.dish_id,body.quantity)
@app.post("/api/groups/import")
def group_import(x_group_invite:str=Header(default=""),uid=Depends(auth)):return groups.import_cart(uid,x_group_invite)

@app.get("/api/orders/{order_id}/stream")
async def order_stream(order_id:str,request:Request,uid=Depends(auth)):
    c.track_order(uid,order_id)
    async def events():
        last=None
        while not await request.is_disconnected():
            order=c.track_order(uid,order_id)
            if order["status"]!=last:
                last=order["status"];yield "data: "+json.dumps(order)+"\n\n"
            if last in ("DELIVERED","CANCELLED"):break
            await asyncio.sleep(2)
    return StreamingResponse(events(),media_type="text/event-stream",headers={"Cache-Control":"no-cache","X-Accel-Buffering":"no"})

@app.post("/api/chat")
async def chat(body:Chat,request:Request,authorization:str=Header(default=""),uid=Depends(auth)):
    from .agent import run_agent
    queue=asyncio.Queue()
    async def emit(event,data):await queue.put({"event":event,"data":data})
    async def work():
        try:
            await run_agent(app,uid,authorization[7:],body.text,emit)
        except Exception as exc:
            import logging
            logging.getLogger("twiggy").exception("Chat failed")
            await emit("error",{"message":"Something went wrong. Your cart is safe; please try again."})
        finally:await queue.put(None)
    async def stream():
        task=asyncio.create_task(work())
        try:
            while True:
                item=await queue.get()
                if item is None:break
                yield "data: "+json.dumps(item,ensure_ascii=False)+"\n\n"
        finally:
            if not task.done():task.cancel()
    return StreamingResponse(stream(),media_type="text/event-stream",headers={"Cache-Control":"no-cache","X-Accel-Buffering":"no"})

app.mount("/static",StaticFiles(directory=ROOT/"static"),name="static")
@app.get("/")
def homepage():return FileResponse(ROOT/"static"/"index.html")
# SDK owns /mcp itself; mount last so REST and static routes retain priority.
app.mount("/",BearerMCP(mcp.streamable_http_app()))

