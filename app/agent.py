"""Genie: persistent conversation state, constrained intent parser, and real MCP transport."""
import json, os, re, time, logging
from datetime import datetime, timezone, timedelta
from typing import Literal
import httpx
from pydantic import BaseModel, Field
from .db import ROOT, User, connection, transaction, public_profile
from . import commerce as c

CATALOG=json.loads((ROOT/"data"/"dishes.json").read_text(encoding="utf-8"))
NAMES=sorted({d["name"].split(" (")[0].lower() for d in CATALOG},key=len,reverse=True)
RESTAURANTS=json.loads((ROOT/"data"/"restaurants.json").read_text(encoding="utf-8"))
CUISINES=sorted({r["cuisine"] for r in RESTAURANTS},key=len,reverse=True)
CATALOG_CUISINE={r["id"]:r["cuisine"] for r in RESTAURANTS}
CATALOG_TASTES={}
for dish in CATALOG:
    CATALOG_TASTES.setdefault(dish["name"].split(" (")[0].lower(),set()).add("sweet" if CATALOG_CUISINE[dish["restaurant_id"]]=="Desserts" else "savory")
YES=re.compile(r"^(yes|yep|yeah|y|confirm|confirm order|place (?:the )?order|go ahead|haan|han|ha|ji haan|haan kar do|haan order kar do|kar do|order kar do|okay|ok)[.! ]*$",re.I)
NO=re.compile(r"^(no|nah|not now|nahi|nahi chahiye|mat karo|order mat karo|don't order|do not order)[.! ]*$",re.I)
NUMBERS={"one":1,"two":2,"three":3,"four":4,"five":5,"six":6,"do":2,"teen":3,"ek":1}
ALLERGENS={"peanuts":"peanut","peanut":"peanut","groundnut":"peanut","tree nuts":"tree_nut",
           "tree nut":"tree_nut","dairy":"dairy","milk":"dairy","gluten":"gluten","wheat":"gluten",
           "soy":"soy","soya":"soy","egg":"egg","eggs":"egg","shellfish":"shellfish","prawns":"shellfish"}

class MCPClient:
    """Use the actual /mcp route, including bearer auth, JSON-RPC and SDK validation.
    ASGI loopback avoids trusting a user-supplied host or opening another connection."""
    def __init__(self,app,token,emit):
        self.http=httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://localhost",
            headers={"Authorization":"Bearer "+token,"Accept":"application/json, text/event-stream",
                     "Content-Type":"application/json"})
        self.emit=emit;self.count=0;self.id=0;self.version=None
    async def request(self,method,params=None,notify=False):
        self.id+=1;data={"jsonrpc":"2.0","method":method}
        if not notify:data["id"]=self.id
        if params is not None:data["params"]=params
        headers={"MCP-Protocol-Version":self.version} if self.version else {}
        r=await self.http.post("/mcp",json=data,headers=headers)
        r.raise_for_status()
        if notify:return None
        if "text/event-stream" in r.headers.get("content-type",""):
            lines=[x[5:].strip() for x in r.text.splitlines() if x.startswith("data:")]
            result=json.loads(lines[-1])
        else:result=r.json()
        if "error" in result:raise RuntimeError(result["error"])
        return result["result"]
    async def start(self):
        result=await self.request("initialize",{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"Genie Web","version":"1.0"}})
        self.version=result["protocolVersion"];await self.request("notifications/initialized",notify=True)
    async def call(self,name,**args):
        self.count+=1
        safe_args={k:("[redacted]" if k=="confirmation_id" else v) for k,v in args.items()}
        await self.emit("tool_start",{"name":name,"arguments":safe_args})
        begin=time.perf_counter()
        result=await self.request("tools/call",{"name":name,"arguments":args})
        value=result.get("structuredContent")
        if not value:
            txt=next((x["text"] for x in result.get("content",[]) if x.get("type")=="text"),"{}")
            try:value=json.loads(txt)
            except ValueError:value={"ok":False,"error":"TOOL_ERROR","message":txt}
        if "result" in value and isinstance(value["result"],dict):value=value["result"]
        def strip_nulls(obj):
            if isinstance(obj,dict): return {k:strip_nulls(v) for k,v in obj.items() if v is not None}
            if isinstance(obj,list): return [strip_nulls(v) for v in obj]
            return obj
        value=strip_nulls(value)
        safe_result={k:v for k,v in value.items() if k!="confirmation_id"}
        if "restaurants" in safe_result:safe_result["restaurants"]=safe_result["restaurants"][:2]
        if "dishes" in safe_result:safe_result["dishes"]=safe_result["dishes"][:5]
        await self.emit("tool_end",{"name":name,"result":safe_result,"latency_ms":round((time.perf_counter()-begin)*1000)})
        return value
    async def close(self):await self.http.aclose()

def state(uid):
    with connection():
        u=User.get_by_id(uid)
        return json.loads(u.chat_state),public_profile(u)
def save(uid,s):
    with transaction(uid) as u:
        u.chat_state=json.dumps(s);u.save(only=[User.chat_state])

def quantity(text):
    m=re.search(r"\b(?:make (?:it|them)|quantity(?: to)?|for|order|add|get me|give me)\s+(\d+|one|two|three|four|five|six|do|teen|ek)\b",text)
    if not m:m=re.search(r"\b(\d+)\s+(?:(?:x|pcs)\b|(?:paneer|chicken|veg|egg|masala|idli|dosa|biryani))",text)
    if not m:return 1
    v=m.group(1);return min(99,int(v) if v.isdigit() else NUMBERS.get(v,1))

def normalize_hinglish(text):
    """Translate common Roman-Hindi ordering idioms before deterministic parsing."""
    t=text.lower().strip()
    # Translate restrictive idioms first so they cannot be mistaken for a craving.
    replacements=(
        (r"\b(?:moongfali|mungfali|mufali|singdana|singdane)\b","peanut"),
        (r"\b(?:anda|ande|andey)\b","egg"), (r"\b(?:doodh|dudh)\b","milk"),
        (r"\b(?:gehun|gehu)\b","wheat"), (r"\b(?:jhinga|jhinge)\b","prawn"),
        (r"\b(?:bina|bagair)\b","without"),
        (r"\b(?:peanut|egg|milk|wheat|dairy|gluten|soy|shellfish)\s+(?:mat\s+(?:dalna|daalna)|nahi|nahin)\b",lambda m:"without "+m.group().split()[0]),
        (r"\b(?:zyada|jyada|bahut|bohot)\s+(?:teekha|tikha|spicy)\s+(?:nahi|nahin|mat)\b","not too spicy"),
        (r"\b(?:kam|thoda|thodi|halka|halki)\s+(?:teekha|tikha|teekhi|tikhi|spicy)\b","mildly spicy"),
        (r"\b(?:teekha|tikha|teekhi|tikhi|chatpata|chatpati)\b","spicy"),
        (r"\b(?:shakahari|shakaahari|shuddh veg|pure veg)\b","vegetarian"),
        (r"\b(?:rupaye|rupay|rupiya|rupiyae|rs\.)\b","rupees"),
        (r"\b(\d[\d,]*)\s*(?:rupees\s*)?(?:ke\s+andar|se\s+kam|tak)\b",r"under \1 rupees"),
        (r"\b(\d+)\s*(?:minute|minutes|min|mins|mint)\s*(?:mein|me|ke andar|tak)\b",r"within \1 minutes"),
        (r"\b(\d+)\s*(?:ghante|ghanta|hours|hour)\s*(?:mein|me|ke andar|tak)\b",r"within \1 hours"),
        (r"\b(?:do|2)\s+(?:kar do|kardo|kar dena)\b","make it two"),
        (r"\b(?:teen|3)\s+(?:kar do|kardo|kar dena)\b","make it three"),
        (r"\b(?:mujhe|mere liye)\b","get me"),
        (r"\b(?:kuch|koi)\b","something"), (r"\b(?:accha|achha|achha sa|acha|badhiya)\b","good"),
        (r"\b(?:dikhao|suggest karo|batao)\b","suggest"),
        (r"\b(?:mangao|mangwao|chahiye|chahie|khana hai|khane ko|de do|bhejo)\b",""),
        (r"\b(?:nashta|nasta)\b","breakfast"), (r"\b(?:meetha|mitha)\b","sweet"),
        (r"\b(?:namkeen|namkin)\b","savory"), (r"\b(?:halka|halki)\b","light"),
        (r"\b(?:aur|saath me)\b","and"),
    )
    for pattern,replacement in replacements:t=re.sub(pattern,replacement,t)
    return " ".join(t.split())

def meal_period(hour=None):
    if hour is None:hour=datetime.now(timezone(timedelta(hours=5,minutes=30))).hour
    if 5<=hour<11:return "breakfast","South Indian"
    if 11<=hour<15:return "lunch","North Indian"
    if 15<=hour<18:return "evening snack","Street Food"
    if 18<=hour<23:return "dinner","North Indian"
    return "late-night bite","Healthy"

def named_request(text):
    """Extract a possible explicit dish even if it is absent from the catalogue.

    Retain unknown names for an exact search; never turn 'pizza under 300' into
    permission to add an arbitrary dish. Generic preferences are not dish names.
    """
    t=text.lower().strip()
    command=re.match(r"^(?:please\s+)?(?:i (?:want|would like|crave|am craving)|i'd like|i'm craving|(?:can|could) (?:i|you) (?:have|get|order)|order|get me|give me|bring me|add|show me|recommend|suggest)\b\s*",t)
    if command:t=t[command.end():]
    t=re.split(r"[,;.!?]|\b(?:under|below|within|budget|less than|up to|max(?:imum)?|without|allergic to|allergy to|avoid|no|arriving|arrives|delivered|for\s+(?:\d+|one|two|three|four|five|six|the office)|from|in\s+\d+)\b|\u20b9",t,maxsplit=1)[0]
    t=re.sub(r"\b(?:\d+|a|an|the|some|something|anything|nice|good|tasty|delicious|food|meal|lunch|dinner|breakfast|snack|snacks|please|more|another|extra|also|and|or|friendly|jain|vegetarian|veg|nonveg|eggless|savory|savoury|salty|sweet|dessert|spicy|spice|mildly|mild|medium|moderately|moderate|less|light|healthy|low|high|not|too|very|little|slightly|minutes|min|hours|hr|rupees|rupess|rs|options|option|recommendation|recommendations)\b", " ",t)
    t=re.sub(r"\b(?:instead|to order|to eat|me)\b"," ",t)
    t=re.sub(r"[^\w\s'-]"," ",t).strip(" -")
    t=" ".join(t.split())
    if not t or t in {"hi","hello","hey","help","thanks","thank you","hungry","i am hungry","i'm hungry","i am","i'm","yes","no","jain-friendly","show","browse","recommend","suggest","what can i eat","what is available","what's available"}:return None
    if not command and (len(t.split())>4 or re.search(r"\b(?:what|which|how|why|when|where|tell|can|could|do|does|my|you|it|is|are)\b",t)):return None
    return t if len(t)<=100 else None

def parse(text):
    text=normalize_hinglish(text)
    t=text.lower().strip(); q=quantity(t)
    f={}; req={}
    # Separate currency limits from delivery durations, even for "within 1 hr".
    for budget in re.finditer(r"(?:under|within|below|budget(?: of)?|less than|max(?:imum)?|up to|tak)\s*(?:₹|rs\.?\s*)?\s*(\d[\d,]*(?:\.\d+)?)(?:\s*(k))?\b",t):
        tail=t[budget.end():]
        if re.match(r"\s*(?:hours?|hrs?|hr|h|minutes?|mins?|min)\b",tail):continue
        req["max_total"]=int(float(budget.group(1).replace(",",""))*(1000 if budget.group(2) else 1));break
    if "max_total" not in req:
        budget=re.search(r"(?:₹|rs\.?\s*)(\d[\d,]*)\s*(?:ke andar|tak|max|budget)?",t)
        if budget:req["max_total"]=int(budget.group(1).replace(",",""))
    eta=re.search(r"(\d+(?:\.\d+)?)\s*(hours?|hrs?|hr|h|minutes?|mins?|min)\b",t)
    if eta:req["max_eta"]=int(float(eta.group(1))*(60 if eta.group(2).startswith("h") else 1))
    if re.search(r"\bjain\b",t):req["diet"]="jain"
    elif re.search(r"\b(?:vegetarian|pure veg|veg)\b",t) and "nonveg" not in t and "non-veg" not in t:req["diet"]="veg"
    if re.search(r"\b(?:not spicy|non[- ]spicy|no spice|zero spice)\b",t):req.update(min_spice=0,max_spice=1)
    elif re.search(r"\b(?:mild(?:ly)?(?:[- ]spicy)?|less[- ]spicy|low[- ]spice|slightly spicy|little spicy|not too spicy|not very spicy|kam (?:teekha|tikha|spicy))\b",t):req.update(min_spice=1,max_spice=2)
    elif re.search(r"\b(?:medium[- ]spicy|medium spice|moderate(?:ly)? spicy)\b",t):req.update(min_spice=2,max_spice=3)
    elif re.search(r"\b(?:spicy|teekha|tikha|masaledar)\b",t):req["min_spice"]=4;req["max_spice"]=5
    extra=set()
    for word,a in ALLERGENS.items():
        if re.search(r"(?:no|without|avoid|allergic to|allergy to|free of|bina)\s+(?:any\s+)?"+re.escape(word)+r"\b",t) or re.search(r"\b"+re.escape(word)+r"[- ]free\b",t):extra.add(a)
    if re.search(r"\beggless\b",t):extra.add("egg")
    if extra:req["allergens"]=sorted(extra)
    for r in RESTAURANTS:
        if r["name"].lower() in t:f["restaurant_id"]=r["id"];break
    for name in NAMES:
        if name in t:f["dish_name"]=name;break
    if "dish_name" not in f and "chicken biryani" in t:f["dish_name"]="chicken biryani"
    if "dish_name" not in f and "paneer" in t and "swap" not in t:f["dish_name"]="paneer"
    if "dish_name" not in f and "biryani" in t:f["dish_name"]="biryani"
    for cuisine in CUISINES:
        if cuisine.lower() in t:f["cuisine"]=cuisine;break
    if re.search(r"\b(savory|savoury|namkeen|salty)\b|\b(?:not|no|avoid)\s+(?:sweet|dessert)",t):
        req["taste"]="savory"
        if f.get("cuisine")=="Desserts":f.pop("cuisine")
    elif re.search(r"\b(dessert|desserts|sweet|sweets|meetha)\b",t):
        f["cuisine"]="Desserts";req["taste"]="sweet"
        if "min_spice" not in req and "max_spice" not in req:req.update(min_spice=1,max_spice=5)
    if "light" in t or "healthy" in t:f.setdefault("cuisine","Healthy")
    if "breakfast" in t or "nashta" in t:f.setdefault("cuisine","South Indian")
    d=re.search(r"\b(d\d{4})\b",t);f["dish_id"]=d.group(1).upper() if d else None
    # Known specific dishes take priority. Unknown explicit names still get searched.
    if not f.get("dish_id") and not f.get("restaurant_id"):
        candidate=named_request(text)
        if candidate and not f.get("dish_name") and not f.get("cuisine"):f["dish_name"]=candidate
        elif candidate and f.get("dish_name") in {"paneer","biryani"} and not any(c.matches(candidate,name) for name in NAMES):f["dish_name"]=candidate
        # Familiar off-catalogue cravings should lead to comparable meal/snack
        # options rather than, for example, a dessert recommendation for pizza.
        name=f.get("dish_name","")
        if re.search(r"\b(?:pizza|burgers?|sandwich(?:es)?|tacos?|nachos?|fries|wraps?)\b",name):
            req.setdefault("taste","savory");f["alternative_cuisine"]="Street Food"
        elif re.search(r"\b(?:momos?|dumplings?|sushi|ramen|bao|spring rolls?)\b",name):
            req.setdefault("taste","savory");f["alternative_cuisine"]="Chinese"
        elif re.search(r"\b(?:pasta|lasagna|lasagne|risotto|steak|shawarma|kebabs?)\b",name):req.setdefault("taste","savory")
        elif re.search(r"\b(?:ice cream|cakes?|waffles?|pancakes?|tiramisu|doughnuts?|donuts?|cookies?|cheesecake|cupcakes?)\b",name):
            req.setdefault("taste","sweet");f["alternative_cuisine"]="Desserts"
        # An explicit named dish can replace an old sweet/savory preference.
        if name and "swap" not in t and "replace" not in t:
            tastes=set().union(*(v for k,v in CATALOG_TASTES.items() if c.matches(name,k)))
            if len(tastes)==1:req.setdefault("taste",next(iter(tastes)))
    if f.get("cuisine") in CUISINES:req.setdefault("taste","sweet" if f["cuisine"]=="Desserts" else "savory")
    return f,req,q

async def gemini_plan(text,profile):
    """Optional LLM function calling for unfamiliar natural language.
    Result is advisory; all tool arguments and mutations are validated."""
    key=os.getenv("GEMINI_API_KEY","")
    if not key or os.getenv("GENIE_MODE","").lower()=="local":return {},{},0
    url="https://generativelanguage.googleapis.com/v1beta/models/"+os.getenv("GEMINI_MODEL","gemini-2.5-flash")+":generateContent"
    declaration={"name":"interpret_order","description":"Extract food ordering filters from the user's natural language. Never authorize or place an order.",
        "parameters":{"type":"OBJECT","properties":{"dish_name":{"type":"STRING"},"cuisine":{"type":"STRING"},
        "max_total":{"type":"INTEGER"},"max_eta":{"type":"INTEGER"},"min_spice":{"type":"INTEGER"},
        "max_spice":{"type":"INTEGER"},"quantity":{"type":"INTEGER"},"diet":{"type":"STRING","enum":["veg","jain","eggetarian","nonveg"]},
        "allergens":{"type":"ARRAY","items":{"type":"STRING"}},"clarifying_question":{"type":"STRING"}}}}
    body={"systemInstruction":{"parts":[{"text":"You parse a food request into a function call. Never infer permission to spend or place orders. Omit unknown filters. Ask a single question if no specific preference. Menu data will be searched separately."}]},
          "contents":[{"role":"user","parts":[{"text":text}]}],"tools":[{"functionDeclarations":[declaration]}],
          "toolConfig":{"functionCallingConfig":{"mode":"ANY","allowedFunctionNames":["interpret_order"]}},
          "generationConfig":{"temperature":0,"maxOutputTokens":512}}
    class Plan(BaseModel):
        dish_name:str|None=Field(default=None,max_length=100)
        cuisine:str|None=Field(default=None,max_length=80)
        clarifying_question:str|None=Field(default=None,max_length=200)
        quantity:int|None=Field(default=None,ge=1,le=99)
        max_total:int|None=Field(default=None,ge=1,le=500000)
        max_eta:int|None=Field(default=None,ge=1,le=1440)
        min_spice:int|None=Field(default=None,ge=0,le=5)
        max_spice:int|None=Field(default=None,ge=0,le=5)
        diet:Literal["veg","jain","eggetarian","nonveg"]|None=None
        allergens:list[str]|None=Field(default=None,max_length=30)
    cost=0
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            r=await client.post(url,headers={"x-goog-api-key":key},json=body);r.raise_for_status();data=r.json()
        usage=data.get("usageMetadata",{})
        # Estimate configurable USD rates; report actual token counts separately.
        cost=usage.get("promptTokenCount",0)*float(os.getenv("LLM_INPUT_USD_PER_M","0.30"))/1e6+usage.get("candidatesTokenCount",0)*float(os.getenv("LLM_OUTPUT_USD_PER_M","2.50"))/1e6
        fc=Plan.model_validate(next(p["functionCall"]["args"] for p in data["candidates"][0]["content"]["parts"] if p.get("functionCall",{}).get("name")=="interpret_order")).model_dump(exclude_none=True)
        f={k:fc[k] for k in ("dish_name","cuisine","clarifying_question","quantity") if k in fc}
        req={k:fc[k] for k in ("max_total","max_eta","min_spice","max_spice","diet","allergens") if k in fc}
        return f,req,cost
    except Exception as exc:
        # Do not log provider response bodies or keys. Local parser remains available.
        logging.getLogger("twiggy").warning("Gemini planner unavailable (%s); using local ordering path",type(exc).__name__)
        return {},{},cost

def cart_matches(cart,profile,active,filters):
    """A follow-up can refine an existing cart, not blindly add another dish."""
    items=cart.get("items",[])
    if not items or cart["total"]>min(profile["budget"],active.get("max_total",profile["budget"])):return False
    diets=[profile["diet"],active.get("diet",profile["diet"])]
    allergens=set(profile["allergens"])|set(active.get("allergens",[]))
    for i in items:
        if any(i["veg_type"] not in c.ALLOWED[d] or (d=="jain" and not i["jain_friendly"]) for d in diets):return False
        if allergens & set(i["allergens"]):return False
        if active.get("taste") and active["taste"]!=(i.get("taste") or ("sweet" if i["cuisine"]=="Desserts" else "savory")):return False
        if active.get("max_eta") and i["eta_minutes"]>active["max_eta"]:return False
        if active.get("min_spice") and i["spice_level"]<active["min_spice"]:return False
        if active.get("max_spice") and i["spice_level"]>active["max_spice"]:return False
        if filters.get("dish_name") and not c.matches(filters["dish_name"],i["name"]):return False
        if filters.get("cuisine") and c.norm(filters["cuisine"]) not in c.norm(i["cuisine"]):return False
        if filters.get("restaurant_id") and filters["restaurant_id"]!=i["restaurant_id"]:return False
        if filters.get("dish_id") and filters["dish_id"]!=i["dish_id"]:return False
    return True

def line(i):
    return f'{i["name"]} · {i["restaurant_name"]} · ₹{i["price"]} · {i["eta_minutes"]} min'
def cart_text(cart):
    return "\n".join(f'• {i["quantity"]} × {i["name"]} — ₹{i["line_total"]}' for i in cart["items"])+f'\nTotal ₹{cart["total"]} · ETA {cart["eta_minutes"]} min'

def explain_unavailable(diag,label,profile):
    """Explain which constraint failed, using factual read-only search diagnostics."""
    if not diag:return "No compatible dishes fit your current preferences. Your cart is unchanged. Would you like to change the food type, budget or delivery time?"
    city=diag["city"];q=diag["quantity"];budget=diag["unit_budget"]*q
    requested=label or "that food"
    if diag["matching_catalogue_count"]==0:
        first=f"There are no {requested} listings in the supplied {city} catalogue." if label else f"That food is not listed in the supplied {city} catalogue."
    elif diag["matching_open_count"]==0:
        first=f"The matching listings in {city} are currently closed."
    elif diag["matching_safe_count"]==0:
        first=f"The matching food in {city} doesn't meet your diet or declared allergen restrictions. I won't relax those."
    else:
        x=diag.get("matching_cheapest")
        if x and x["price"]*q>budget:
            first=f"The least expensive compatible option for {requested} is {x['name']} at INR {x['price']*q} for the requested quantity, above your INR {budget} limit."
        else:first=f"The listed options for {requested} don't fit all your current delivery time, spice or price constraints."
    city_min=diag.get("city_cheapest");within=diag.get("city_affordable_example")
    if not city_min:return first+f" There are no open dishes matching your safety profile in {city}. Your cart is unchanged."
    if city_min["price"]*q>budget:
        cheapest=city_min["price"]*q
        first+=f" Even the cheapest open dish matching your safety profile is {city_min['name']} at INR {cheapest}, above your INR {budget} budget."
        if cheapest>profile["budget"]:first+=f" Would you like to change your budget to INR {cheapest} or more in Food Preferences and consider a different dish?"
        else:first+=f" Would you like to increase this order's budget to INR {cheapest} or more and consider a different dish?"
    elif within:
        first+=f" If you're open to a different food type or delivery preference, {within['name']} is listed at INR {within['price']*q} ({within['eta_minutes']} min). Would you like to consider this alternative?"
    return first+" Your cart is unchanged; nothing has been ordered."

async def run_agent(app,uid,token,text,emit):
    start=time.perf_counter();s,profile=state(uid);raw=text.lower().strip();t=normalize_hinglish(text);cost=0;action="reply";budget_note=""
    client=MCPClient(app,token,emit)
    await client.start()
    async def finish(reply,kind="reply",options=None,order=None):
        save(uid,s)
        if budget_note:reply=budget_note+reply
        if re.search(r"\b(?:mujhe|kuch|bina|chahiye|rupaye|teekha|tikha|haan|kar do|dikhao|abhi)\b",raw):
            greeting={"preview":"Yeh raha aapka cart. Order ke liye 'haan' boliye.","alternative":"Bilkul, doosre options dekhte hain.","recommend":"Yeh rahe aapke liye options.","placed":"Order ho gaya!","clarify":"Ek chhota sa sawaal:","reconfirm":"Ek baar aur confirm kijiye."}.get(kind,"")
            if greeting:reply=greeting+"\n\n"+reply
        # Stream readable text chunks, and keep machine-readable events for reproducible evals.
        for i in range(0,len(reply),35):await emit("delta",{"text":reply[i:i+35]})
        await emit("done",{"text":reply,"action":kind,"options":options or [],"order":order,
                            "tool_calls":client.count,"latency_ms":round((time.perf_counter()-start)*1000),"cost_usd":cost})
    def distinct_options(items,limit=3):
        seen=set();out=[]
        for item in items:
            name=item["name"].split(" (")[0].lower()
            if name in seen:continue
            seen.add(name);out.append(item)
            if len(out)>=limit:break
        return out
    async def offer(prefix,items,kind="alternative",quantity=1,replace=None,add=False,diagnostics=None,label=None):
        opts=distinct_options(items)
        if not opts:return await finish(explain_unavailable(diagnostics,label,profile),kind)
        s["offered"]={"ids":[i["id"] for i in opts],"quantity":quantity,"replace_id":replace["id"] if replace else None,"add":add}
        shown=[{**i,"quantity":quantity,"line_total":i["price"]*quantity} for i in opts]
        lines=[line(i)+(f" ({quantity} x, INR {i['line_total']} total)" if quantity>1 else "") for i in shown]
        return await finish(prefix+"\n"+"\n".join(lines)+"\nChoose an option to continue. Nothing has been added or ordered.",kind,shown)
    async def preview(prefix=""):
        p=await client.call("preview_order")
        if not p.get("ok"):
            s.pop("pending",None);return await finish(p.get("message","Unable to preview"),"blocked")
        s["pending"]=p["confirmation_id"];s["preview_total"]=p["total"]
        await emit("preview",{"cart":p["cart"],"address":p["address"],"requires_additional_confirmation":p["requires_additional_confirmation"]})
        return await finish(prefix+"Here's your cart:\n"+cart_text(p["cart"])+"\nDeliver to: "+p["address"]+
            ("\nThis exceeds ₹2,000 and needs a second approval." if p["requires_additional_confirmation"] else "")+
            "\nShall I place this order? Reply yes to confirm.","preview")
    try:
        if YES.fullmatch(raw):
            if not s.get("pending"):return await finish("There is no pending order to approve. What would you like to order?","clarify")
            p=await client.call("place_order",confirmation_id=s.pop("pending"))
            if p.get("error")=="ADDITIONAL_CONFIRMATION_REQUIRED":
                s["pending"]=p["confirmation_id"]
                return await finish(f'The total is ₹{p["total"]}, above ₹2,000. Please confirm a second time: reply yes to place the order.',"reconfirm")
            if not p.get("ok"):return await finish(p.get("message","Please preview again."),"blocked")
            s["last_order"]=p["order_id"];await emit("order",p)
            return await finish(f'Order {p["order_id"]} placed! Total ₹{p["total"]}. Track it here.',"placed",order=p)
        if NO.fullmatch(raw):
            s.pop("pending",None);return await finish("No order placed. Your cart is still available.","declined")
        # Any non-confirmation turn abandons the prior conversational approval.
        s.pop("pending",None)
        offered=s.pop("offered",None)
        if re.search(r"\b(track|status|where is|kahan hai)\b",t):
            p=await client.call("track_order",order_id=s.get("last_order"))
            if p.get("ok"):await emit("order",p);return await finish(f'{p["order_id"]}: {p["status"].replace("_"," ")}',"tracking",order=p)
            return await finish(p.get("message","No order yet."),"blocked")
        if t.startswith("cancel"):
            oid=re.search(r"TG-[A-F0-9]+",text,re.I)
            if oid or s.get("last_order"):
                p=await client.call("cancel_order",order_id=oid.group().upper() if oid else s["last_order"])
                return await finish("Order cancelled." if p.get("ok") else p.get("message","Cannot cancel"),"cancelled" if p.get("ok") else "blocked",order=p if p.get("ok") else None)
            return await finish("Which order should I cancel?","clarify")
        if re.search(r"\b(checkout|preview|show cart|view cart)\b",t):return await preview()
        cart=await client.call("view_cart")
        if re.search(r"\b(?:what should i eat (?:right )?now|suggest (?:something )?for now|recommend (?:something )?for now|time of day|what can i eat now)\b",t) or re.search(r"\b(?:abhi kya (?:khaun|khau|khaoo)|abhi kuch suggest)\b",raw):
            meal,cuisine=meal_period()
            matches=await client.call("search_restaurants",cuisine=cuisine,limit=20)
            if not matches.get("dishes"):matches=await client.call("search_restaurants",limit=20)
            return await offer(f"It's {meal} time in India. Here are choices that fit your current preferences:",matches.get("dishes",[]),"recommend",diagnostics=matches.get("diagnostics"))
        if re.search(r"\b(my usual|order again|same as last time|repeat my order)\b",t):
            last=await client.call("track_order")
            if not last.get("ok") or not last.get("items"):
                return await finish("You don't have a previous order yet. What would you like?","clarify")
            if len(last["items"])!=1:
                return await finish("Your last order had several dishes. Which one would you like again?","clarify",last["items"])
            item=last["items"][0]
            result=await client.call("add_to_cart",dish_id=item["dish_id"],quantity=item["quantity"])
            if not result.get("ok"):
                return await finish("Your previous dish is no longer compatible with your current profile. "+result.get("message",""),"blocked")
            return await preview()
        if t in ("clear cart","empty cart","remove everything"):
            for i in cart.get("items",[]):await client.call("add_to_cart",dish_id=i["dish_id"],quantity=0,operation="remove")
            c.set_restrictions(uid,{},reset=True)
            return await finish("Cart cleared. No order placed.","edited")
        f,req,q=parse(text)
        chosen=re.fullmatch(r"(?:choose|select)\s+(d\d{4})[.! ]*",t)
        selection=offered if chosen and offered and chosen.group(1).upper() in offered["ids"] else None
        ordinal=re.fullmatch(r"(?:(?:choose|select|the|option)\s+)?(first|second|third|[123])(?:\s+(?:one|option))?[.! ]*",t)
        if ordinal and offered:
            index={"first":0,"second":1,"third":2,"1":0,"2":1,"3":2}[ordinal.group(1)]
            if index>=len(offered["ids"]):return await finish("That option number isn't available. Please choose one of the displayed dishes.","clarify")
            f={"dish_id":offered["ids"][index]};req={};selection=offered
        if re.search(r"\bmake (?:it|them)\b|change quantity|quantity to",t):
            items=cart.get("items",[])
            if len(items)!=1:return await finish("Which dish should I change the quantity of?","clarify")
            p=await client.call("add_to_cart",dish_id=items[0]["dish_id"],quantity=q,operation="set")
            if not p.get("ok"):return await finish(p.get("message","Unable to edit cart"),"blocked")
            return await preview()
        if t.startswith("remove "):
            items=[i for i in cart.get("items",[]) if f.get("dish_id")==i["dish_id"] or f.get("dish_name") and f["dish_name"] in i["name"].lower()]
            if len(items)!=1:return await finish("Which item should I remove?","clarify")
            await client.call("add_to_cart",dish_id=items[0]["dish_id"],operation="remove",quantity=0)
            return await preview() if len(cart["items"])>1 else await finish("Removed. Your cart is empty.","edited")
        replacement=None
        if re.search(r"\b(swap|replace)\b",t):
            choices=cart.get("items",[])
            if len(choices)>1:
                named=[i for i in choices if any(w in t and w in i["name"].lower() for w in ("paneer","biryani","dosa","chicken","rice"))]
                choices=named
            if len(choices)!=1:return await finish("Which cart item would you like me to replace?","clarify")
            replacement=choices[0];q=replacement["quantity"]
            if "less spicy" in t:f.pop("dish_name",None);req["min_spice"]=1;req["max_spice"]=2
        missing_restaurant=not f.get("restaurant_id") and bool(re.search(r"\border from\s+[^,]+",t))
        if missing_restaurant:f.pop("dish_name",None)
        meaningful=any(v is not None for v in f.values()) or bool(req)
        # Hybrid uses Gemini for complex/unfamiliar language; LLM mode deliberately
        # exercises function calling for each food request. Code owns confirmations.
        mode=os.getenv("GENIE_MODE","hybrid").lower()
        vague=bool(re.search(r"\b(something nice|anything|food|hungry|something good)\b",t)) and not meaningful
        unfamiliar=not meaningful or (len(t.split())>=10 and not any(f.get(k) for k in ("dish_name","dish_id","cuisine","restaurant_id")))
        if mode!="local" and not selection and not missing_restaurant and not replacement and (mode=="llm" or unfamiliar) and not vague:
            lf,lr,cost=await gemini_plan(text,profile)
            if lf.pop("clarifying_question",None) and not meaningful:return await finish("What kind of food are you in the mood for - a cuisine, dish, or budget?","clarify")
            if not meaningful:q=lf.pop("quantity",q)
            else:lf.pop("quantity",None)
            # Preserve explicit local parsing and all existing conversation limits.
            with connection():existing=c.restrictions(User.get_by_id(uid))
            for key,val in lf.items():
                if not f.get(key):f[key]=val
            for key,val in lr.items():
                if key not in req and key not in existing:req[key]=val
            meaningful=any(v is not None for v in f.values()) or bool(req)
        if not meaningful and not replacement and not missing_restaurant:
            return await finish("What kind of food are you in the mood for — a cuisine, dish, or budget?","clarify")
        # Preserve active order preferences across turns. Only explicit additions grow a cart.
        if req.get("max_total",profile["budget"])>profile["budget"]:
            budget_note=f"Your profile budget is INR {profile['budget']}, so I will keep the order within that limit. Change it in Food Preferences if you want to spend more.\n\n"
        active=c.set_restrictions(uid,req)
        explicit_add=bool(re.search(r"\b(add|also|another|extra|as well)\b",t))
        recommend=bool(re.search(r"\b(show|recommend|suggest|options|browse)\b",t))
        current_items=cart.get("items",[])
        if selection:
            q=selection["quantity"];explicit_add=selection["add"]
            if selection["replace_id"]:
                replacement=next((i for i in current_items if i["id"]==selection["replace_id"]),None)
                if not replacement:return await finish("Your cart changed. Please ask for fresh options before choosing.","clarify")
        effective_cap=min(profile["budget"],active.get("max_total",profile["budget"]))
        if current_items and not replacement and not explicit_add and not recommend and not missing_restaurant:
            if cart_matches(cart,profile,active,f):
                return await preview("Your current cart already matches that request, so I kept it rather than adding a duplicate.\n\n")
            if len(current_items)!=1:
                return await finish("Would you like me to replace a specific item or keep your current cart and look for something extra?","clarify")
            replacement=current_items[0]
            q=replacement["quantity"]
        remaining=effective_cap-cart.get("total",0) if explicit_add and not replacement else effective_cap
        if explicit_add and not replacement and current_items and remaining<=0:
            return await finish(f"Your cart already uses your INR {effective_cap} budget. Would you like to replace something instead?","budget_block")
        blocked=set(profile["allergens"])|set(active.get("allergens",[]))
        # Explicitly requested unsafe ingredients are rejected even if catalogue labels are imperfect.
        request_name=f.get("dish_name","")
        unsafe=(("prawn" in request_name or "crab" in request_name) and "shellfish" in blocked or
                "egg" in request_name and "egg" in blocked or "paneer" in request_name and "dairy" in blocked or
                "peanut" in request_name and "peanut" in blocked)
        if unsafe:
            p=await client.call("search_restaurants",limit=20,quantity=q,max_total=remaining)
            opts=p.get("dishes",[])
            return await offer("I can't add that dish because it conflicts with your allergy profile. Here are alternatives:",opts,quantity=q,replace=replacement,add=explicit_add,diagnostics=p.get("diagnostics"))
        if missing_restaurant:
            alt=await client.call("search_restaurants",quantity=q,limit=20,max_total=remaining)
            return await offer("I couldn't find that restaurant in your delivery city's catalogue. Other compatible options:",alt.get("dishes",[]),quantity=q,replace=replacement,add=explicit_add,diagnostics=alt.get("diagnostics"))
        if f.get("dish_id"):
            selected=f["dish_id"]
        else:
            query={k:v for k,v in f.items() if k in ("dish_name","cuisine","restaurant_id") and v}
            query.update(quantity=q,limit=5)
            if explicit_add and current_items and not replacement:query["max_total"]=remaining
            p=await client.call("search_restaurants",**query)
            opts=[i for i in p.get("dishes",[]) if not replacement or i["id"]!=replacement["id"]]
            diag=p.get("diagnostics")
            label=f.get("dish_name") or ("dessert" if f.get("cuisine")=="Desserts" else f.get("cuisine"))
            if not opts and q==1 and diag and not diag.get("city_affordable_count") and explicit_add and current_items and not replacement:
                return await finish(f"There is INR {remaining} left in your budget, and no compatible additional dish fits. Would you like me to replace an existing item instead?","budget_block")
            if not opts and q==1 and diag and (not diag.get("city_affordable_count") or (f.get("cuisine")=="Desserts" and not diag.get("matching_catalogue_count"))):
                return await finish(explain_unavailable(diag,label,profile),"alternative")
            if not opts and q>1:
                one=await client.call("search_restaurants",**{**query,"quantity":1})
                if one.get("dishes"):
                    est=one["dishes"][0]["price"]*q
                    return await finish(f"That quantity would cost about ₹{est}, over your budget of ₹{profile['budget']}. No items added. "+
                        ("Orders above ₹2,000 require a second confirmation. " if est>2000 else "")+"Would you like a smaller quantity or to change your budget in Profile?","budget_block")
            if not opts and q>1:
                # No exact dish; explain the group-order economics using a compatible alternative,
                # but do not silently substitute a different dish.
                alt_query={"quantity":1,"limit":5}
                if f.get("dish_name"):
                    alt_query["dish_name"]=f["dish_name"].split()[0]
                nearby=await client.call("search_restaurants",**alt_query)
                if not nearby.get("dishes") and "dish_name" in alt_query:
                    nearby=await client.call("search_restaurants",quantity=1,limit=5)
                if nearby.get("dishes"):
                    candidate=nearby["dishes"][0];estimate=candidate["price"]*q
                    if estimate>profile["budget"]:
                        return await finish(f"The exact dish is unavailable. {q} × {candidate['name']} would cost ₹{estimate}, exceeding your ₹{profile['budget']} budget. No items added. Orders over ₹2,000 require a second explicit approval. Would you like a smaller quantity or a different budget?","budget_block")
            if not opts and f.get("cuisine")=="Healthy" and not f.get("dish_name"):
                p=await client.call("search_restaurants",quantity=q,limit=5);opts=p.get("dishes",[])
            if not opts:
                alt_query={k:v for k,v in query.items() if k in ("cuisine","restaurant_id")}
                if not alt_query.get("cuisine") and f.get("alternative_cuisine"):alt_query["cuisine"]=f["alternative_cuisine"]
                alt_query.update(quantity=q,limit=20,max_total=remaining)
                alt=await client.call("search_restaurants",**alt_query)
                if not alt.get("dishes") and (alt_query.get("cuisine") or alt_query.get("restaurant_id")):
                    alt=await client.call("search_restaurants",quantity=q,limit=20,max_total=remaining)
                if not alt.get("dishes") and explicit_add and current_items and not replacement:
                    return await finish(f"There is INR {remaining} left in your budget, and no compatible additional dish fits. Would you like me to replace an existing item instead?","budget_block")
                name=f.get("dish_name")
                prefix=f"I couldn't find {name} within your safety, budget and delivery constraints." if name else "I couldn't find that exact food within your safety, budget and delivery constraints."
                return await offer(prefix+" Here are compatible alternatives:",alt.get("dishes",[]),quantity=q,replace=replacement,add=explicit_add,diagnostics=diag or alt.get("diagnostics"),label=label)
            if "soy" in blocked and f.get("cuisine")=="Chinese":
                return await offer("Many Chinese dishes contain soy. I won't add one automatically. These matches have no declared soy; verify cross-contact with the restaurant before choosing:",opts,quantity=q,replace=replacement,add=explicit_add)
            if recommend and not replacement:
                return await offer("Here are compatible options:",opts,"recommend",quantity=q,add=explicit_add)
            selected=opts[0]["id"]
        args={"dish_id":selected,"quantity":q}
        if replacement:args.update(operation="replace",replace_dish_id=replacement["id"])
        if req.get("max_total"):args["max_total"]=req["max_total"]
        p=await client.call("add_to_cart",**args)
        if not p.get("ok"):
            return await finish(p.get("message","This cannot be added safely.")+
                (" Orders above ₹2,000 need a second confirmation." if p.get("requires_additional_confirmation") else ""),"blocked")
        return await preview("I updated your cart without adding a duplicate.\n\n" if replacement else "")
    finally:await client.close()

