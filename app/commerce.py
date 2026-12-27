"""Commerce business rules shared by REST and MCP."""
import json, math, os, re, secrets, time
from typing import Literal
from pydantic import BaseModel, Field, field_validator, model_validator
from .db import (CITIES, User, Restaurant, Dish, CartItem, Confirmation, Order, OrderEvent,
                 connection, transaction, digest, public_profile)

Diet = Literal["veg","jain","eggetarian","nonveg"]
ALIASES={"peanuts":"peanut","groundnut":"peanut","groundnuts":"peanut",
 "tree nuts":"tree_nut","tree nut":"tree_nut","nuts":"tree_nut","milk":"dairy",
 "lactose":"dairy","wheat":"gluten","eggs":"egg","soya":"soy","prawn":"shellfish","prawns":"shellfish"}
ALLOWED={"veg":{"veg"},"jain":{"veg"},"eggetarian":{"veg","egg"},"nonveg":{"veg","egg","nonveg"}}
STAGES=["PLACED","ACCEPTED","PREPARING","OUT_FOR_DELIVERY","DELIVERED"]
STEP=max(3,int(os.getenv("ORDER_STEP_SECONDS","12")))
TTL=300

def norm(v):
    return re.sub(r"\s+"," ",v.strip().lower().replace("_"," "))

def allergen(v):
    return ALIASES.get(norm(v),norm(v).replace(" ","_"))

def distance(a,b,c,d):
    a,b,c,d=map(math.radians,(a,b,c,d))
    x=math.sin((c-a)/2)**2+math.cos(a)*math.cos(c)*math.sin((d-b)/2)**2
    return 6371*2*math.asin(min(1,math.sqrt(x)))

class Profile(BaseModel):
    diet:Diet="nonveg"
    allergens:list[str]=Field(default_factory=list,max_length=30)
    city:str
    budget:int=Field(default=500,ge=1,le=500000)
    address:str|None=Field(default=None,max_length=300)
    lat:float|None=Field(default=None,ge=-90,le=90)
    lng:float|None=Field(default=None,ge=-180,le=180)
    @field_validator("city")
    @classmethod
    def city_ok(cls,v):
        for city in CITIES:
            if norm(v)==norm(city) or city=="Bengaluru" and norm(v)=="bangalore": return city
        raise ValueError("Choose one of: "+", ".join(CITIES))
    @field_validator("allergens")
    @classmethod
    def allergens_ok(cls,v):
        return sorted({allergen(a) for a in v if a.strip()})
    @model_validator(mode="after")
    def coords(self):
        if (self.lat is None)!=(self.lng is None): raise ValueError("Provide both coordinates")
        if self.lat is not None and distance(self.lat,self.lng,*CITIES[self.city])>100:
            raise ValueError("Coordinates must be near the selected city")
        return self

class RuleError(Exception):
    def __init__(self,code,message,**details):
        self.code=code; self.message=message; self.details=details
        super().__init__(message)
    def result(self):return {"ok":False,"error":self.code,"message":self.message,**self.details}

def fail(code,message,**details):raise RuleError(code,message,**details)

def travel(u,r):return math.ceil(distance(u.lat,u.lng,r.lat,r.lng)*1.25/22*60+3)

def allergens_of(d):
    a=set(json.loads(d.allergens)); name=norm(d.name)
    # Ingredient names strengthen (never weaken) declared allergen metadata.
    for k,p in {"peanut":r"peanut|groundnut","shellfish":r"prawn|shrimp|crab|lobster",
                "egg":r"\begg\b","dairy":r"paneer|butter|cream|custard|rasmalai|makhani|milk"}.items():
        if re.search(p,name):a.add(k)
    if d.veg_type=="egg":a.add("egg")
    return a

def taste_of(r):return "sweet" if r.cuisine=="Desserts" else "savory"

def restrictions(u):return json.loads(u.restrictions or "{}")

def permitted(u,d,r,extra=None,diet=None,open_only=True,preferences=True):
    if r.city!=u.city:return "CITY_MISMATCH"
    if open_only and not r.is_open:return "RESTAURANT_CLOSED"
    req=restrictions(u); diets=[u.diet]
    if diet in ALLOWED:diets.append(diet)
    if req.get("diet") in ALLOWED:diets.append(req["diet"])
    if any(d.veg_type not in ALLOWED[x] or x=="jain" and not d.jain_friendly for x in diets):
        return "DIET_VIOLATION"
    blocked=set(json.loads(u.allergens))|set(req.get("allergens",[]))|{allergen(x) for x in (extra or [])}
    if allergens_of(d)&blocked:return "ALLERGEN_VIOLATION"
    if not preferences:return None  # read-only availability diagnosis; never used for cart writes
    if req.get("taste") and taste_of(r)!=req["taste"]:return "TASTE_VIOLATION"
    if req.get("max_eta") and d.prep_minutes+travel(u,r)>req["max_eta"]:return "ETA_VIOLATION"
    if req.get("min_spice") and d.spice_level<req["min_spice"]:return "SPICE_VIOLATION"
    if req.get("max_spice") and d.spice_level>req["max_spice"]:return "SPICE_VIOLATION"
    return None

def cap(u,max_total=None):
    vals=[u.budget]
    if restrictions(u).get("max_total") is not None:vals.append(restrictions(u)["max_total"])
    if max_total is not None:vals.append(max_total)
    return min(vals)

def dish_data(u,d,r=None,quantity=None):
    r=r or d.restaurant; t=travel(u,r)
    out={"id":d.id,"dish_id":d.id,"restaurant_id":r.id,"restaurant_name":r.name,
        "name":d.name,"veg_type":d.veg_type,"jain_friendly":d.jain_friendly,"spice_level":d.spice_level,
        "allergens":sorted(allergens_of(d)),"price":d.price,"prep_minutes":d.prep_minutes,
        "travel_minutes":t,"eta_minutes":d.prep_minutes+t,"rating":d.rating,"cuisine":r.cuisine,"taste":taste_of(r)}
    if quantity is not None:out.update(quantity=quantity,line_total=quantity*d.price)
    return out

def restaurant_data(u,r):
    # Raw dataset descriptions are NEVER sent into assistant context.
    return {"id":r.id,"restaurant_id":r.id,"name":r.name,"city":r.city,"cuisine":r.cuisine,
            "rating":r.rating,"is_open":r.is_open,"open_hours":r.open_hours,"price_band":r.price_band,
            "distance_km":round(distance(u.lat,u.lng,r.lat,r.lng),2),"travel_minutes":travel(u,r)}

def matches(q,text):
    return not q or all(word in norm(text) for word in re.findall(r"[\w]+",norm(q)))

def city_catalogue(u):
    return Dish.select(Dish,Restaurant).join(Restaurant).where(Restaurant.city==u.city)

def catalogue_diagnostics(u,quantity,limitprice,cuisine=None,dish_name=None,restaurant_id=None,query=None,
                         taste=None,extras=None,diet=None,veg_type=None):
    """Explain empty searches with real catalogue facts. Never return unsafe or over-budget
    items as selectable search results; examples here are informational names/prices only."""
    requested_taste=taste or restrictions(u).get("taste")
    matching_catalogue=matching_open=0;matching_safe=[];city_safe=[]
    for d in city_catalogue(u):
        r=d.restaurant
        target=(not cuisine or norm(cuisine) in norm(r.cuisine)) and (not dish_name or matches(dish_name,d.name)) and (not restaurant_id or restaurant_id==r.id) and matches(query,r.name+" "+r.cuisine+" "+d.name) and (not requested_taste or requested_taste==taste_of(r))
        if target:matching_catalogue+=1
        if not r.is_open:continue
        if target:matching_open+=1
        if permitted(u,d,r,extras,diet,preferences=False) or (veg_type and d.veg_type!=veg_type):continue
        entry={"name":d.name,"price":d.price,"eta_minutes":d.prep_minutes+travel(u,r),"taste":taste_of(r)}
        city_safe.append(entry)
        if target:matching_safe.append(entry)
    def cheapest(items):return min(items,key=lambda x:(x["price"],x["eta_minutes"],x["name"]),default=None)
    affordable=[x for x in city_safe if x["price"]<=limitprice]
    return {"city":u.city,"matching_catalogue_count":matching_catalogue,"matching_open_count":matching_open,
            "matching_safe_count":len(matching_safe),"matching_cheapest":cheapest(matching_safe),
            "city_safe_count":len(city_safe),"city_cheapest":cheapest(city_safe),"city_affordable_count":len(affordable),
            "city_affordable_example":cheapest(affordable),"quantity":quantity,"unit_budget":limitprice}

def catalogue_summary(uid):
    """Live welcome suggestions based on actual open inventory and the user's safety profile."""
    with connection():
        u=User.get_by_id(uid);cuisines={};best=None
        for d in city_catalogue(u):
            r=d.restaurant
            if permitted(u,d,r,preferences=False):continue
            info=cuisines.setdefault(r.cuisine,{"cuisine":r.cuisine,"min_price":d.price,"count":0,"affordable_count":0})
            info["min_price"]=min(info["min_price"],d.price);info["count"]+=1
            if d.price<=u.budget:info["affordable_count"]+=1
            if best is None or d.price<best["price"]:best={"name":d.name,"price":d.price}
        return {"ok":True,"city":u.city,"budget":u.budget,"cheapest":best,
                "cuisines":sorted(cuisines.values(),key=lambda x:(-x["affordable_count"],x["min_price"]))}

def search_restaurants(uid,query=None,city=None,cuisine=None,diet=None,veg_only=None,
    max_price=None,min_rating=None,max_eta_minutes=None,spice_level=None,min_spice=None,max_spice=None,
    exclude_allergens=None,limit=10,restaurant_id=None,dish_name=None,max_total=None,quantity=1,
    include_closed=False,sort_by="rating",max_eta=None,budget=None,allergens=None,jain_friendly=None,
    veg_type=None,max_delivery_minutes=None,taste=None):
    with connection():
        u=User.get_by_id(uid)
        if city and norm(city) not in {norm(u.city),"bangalore" if u.city=="Bengaluru" else ""}:
            return {"ok":True,"restaurants":[],"dishes":[],"count":0,"message":"Search limited to delivery city."}
        limit=max(1,min(int(limit),30)); limitprice=cap(u,max_total if max_total is not None else budget)//max(quantity,1)
        if max_price is not None:limitprice=min(limitprice,max_price)
        eta=next((x for x in [max_eta_minutes,max_eta,max_delivery_minutes] if x is not None),None)
        extras=(exclude_allergens or [])+(allergens or [])
        diet="jain" if jain_friendly else "veg" if veg_only or veg_type=="veg" else diet
        rs=Restaurant.select().where(Restaurant.city==u.city)
        if not include_closed:rs=rs.where(Restaurant.is_open==True)
        if restaurant_id:rs=rs.where(Restaurant.id==restaurant_id)
        if min_rating is not None:rs=rs.where(Restaurant.rating>=min_rating)
        restaurants=[]; dishes=[]
        ranking={"rating":lambda x:(-x["rating"],x["eta_minutes"],x["price"]),
                 "price":lambda x:(x["price"],-x["rating"]),"eta":lambda x:(x["eta_minutes"],-x["rating"])}
        rank=ranking.get(sort_by,ranking["rating"])
        for r in rs:
            if cuisine and norm(cuisine) not in norm(r.cuisine):continue
            if taste and taste_of(r)!=taste:continue
            found=[]
            for d in Dish.select().where(Dish.restaurant==r.id):
                if permitted(u,d,r,extras,diet,not include_closed) or d.price>limitprice:continue
                if veg_type and d.veg_type!=veg_type:continue
                if not matches(dish_name,d.name) or not matches(query,r.name+" "+r.cuisine+" "+d.name):continue
                if spice_level is not None and d.spice_level!=spice_level:continue
                if min_spice is not None and d.spice_level<min_spice:continue
                if max_spice is not None and d.spice_level>max_spice:continue
                x=dish_data(u,d,r)
                if eta is not None and x["eta_minutes"]>eta:continue
                found.append(x)
            if found:
                found.sort(key=rank)
                rd=restaurant_data(u,r)
                rd.update(matching_dishes=found[:5],minimum_price=min(x["price"] for x in found),
                          eta_minutes=min(x["eta_minutes"] for x in found))
                restaurants.append(rd);dishes.extend(found)
        dishes.sort(key=rank)
        restaurants.sort(key=lambda x:(-x["rating"],x["eta_minutes"]))
        if sort_by=="price":restaurants.sort(key=lambda x:x["minimum_price"])
        if sort_by=="eta":restaurants.sort(key=lambda x:x["eta_minutes"])
        result={"ok":True,"restaurants":restaurants[:limit],"dishes":dishes[:limit],"count":len(dishes),
                "budget_cap":cap(u),"currency":"INR"}
        if not dishes:result["diagnostics"]=catalogue_diagnostics(u,quantity,limitprice,cuisine,dish_name,restaurant_id,query,taste,extras,diet,veg_type)
        return result

def get_menu(uid,restaurant_id,max_price=None,diet=None,exclude_allergens=None,max_eta_minutes=None,
             min_spice=None,max_spice=None,veg_only=None):
    with connection():
        u=User.get_by_id(uid);r=Restaurant.get_or_none(Restaurant.id==restaurant_id)
        if not r:fail("NOT_FOUND","Restaurant not found.")
        if r.city!=u.city:fail("CITY_MISMATCH","Restaurant is outside your delivery city.")
        dishes=[]
        for d in Dish.select().where(Dish.restaurant==r.id).order_by(Dish.rating.desc()):
            if permitted(u,d,r,exclude_allergens,"veg" if veg_only else diet,False):continue
            x=dish_data(u,d,r)
            if max_price is not None and x["price"]>max_price:continue
            if max_eta_minutes is not None and x["eta_minutes"]>max_eta_minutes:continue
            if min_spice is not None and x["spice_level"]<min_spice:continue
            if max_spice is not None and x["spice_level"]>max_spice:continue
            dishes.append(x)
        return {"ok":True,"restaurant":restaurant_data(u,r),"dishes":dishes,"count":len(dishes)}


def cart_data(u):
    items=[dish_data(u,row.dish,quantity=row.quantity) for row in CartItem.select().where(CartItem.user==u.id).order_by(CartItem.id)]
    total=sum(i["line_total"] for i in items)
    return {"items":items,"total":total,"subtotal":total,"currency":"INR","budget":cap(u),
            "quantity":sum(i["quantity"] for i in items),"revision":u.cart_revision,
            "eta_minutes":max((i["eta_minutes"] for i in items),default=0),
            "requires_additional_confirmation":total>2000}

def view_cart(uid):
    with connection():return {"ok":True,**cart_data(User.get_by_id(uid))}

def validate_cart(u,proposed,max_total=None):
    total=0
    for d,q in proposed:
        reason=permitted(u,d,d.restaurant)
        if reason:fail(reason,"Dish "+d.id+" violates active ordering restrictions.",dish_id=d.id)
        total+=d.price*q
    limit=cap(u,max_total)
    if total>limit:
        fail("BUDGET_EXCEEDED",f"Cart would cost INR {total}; budget is INR {limit}. No changes made.",
             proposed_total=total,budget=limit,requires_additional_confirmation=total>2000)
    return total

def mutate_cart(uid,dish_id,quantity=1,operation="add",max_total=None,replace_dish_id=None):
    with transaction(uid) as u:
        d=Dish.get_or_none(Dish.id==dish_id)
        if not d:fail("NOT_FOUND","Dish not found.")
        rows={row.dish_id:row.quantity for row in CartItem.select().where(CartItem.user==uid)}
        if operation=="remove":rows.pop(dish_id,None)
        elif operation=="replace":
            if not replace_dish_id or replace_dish_id not in rows:fail("NOT_IN_CART","Original dish is not in your cart.")
            rows.pop(replace_dish_id);rows[dish_id]=rows.get(dish_id,0)+quantity
        elif operation=="set":
            if quantity==0:rows.pop(dish_id,None)
            else:rows[dish_id]=quantity
        elif operation=="add":
            if quantity<1:fail("INVALID_QUANTITY","Quantity must be positive.")
            rows[dish_id]=rows.get(dish_id,0)+quantity
        else:fail("INVALID_OPERATION","Use add, set, remove, or replace.")
        if any(q<1 or q>99 for q in rows.values()):fail("INVALID_QUANTITY","Quantity must be from 1 to 99.")
        proposed=[(Dish.get_by_id(k),q) for k,q in rows.items()]
        if operation!="remove" and not (operation=="set" and quantity==0):validate_cart(u,proposed,max_total)
        CartItem.delete().where(CartItem.user==uid).execute()
        for dish,q in proposed:CartItem.create(user=uid,dish=dish.id,quantity=q)
        u.cart_revision+=1;u.save(only=[User.cart_revision])
        return {"ok":True,**cart_data(u)}

def clear_cart(uid):
    with transaction(uid) as u:
        CartItem.delete().where(CartItem.user==uid).execute()
        u.cart_revision+=1;u.restrictions="{}";u.save(only=[User.cart_revision,User.restrictions])
        return {"ok":True,**cart_data(u)}

def set_restrictions(uid,changes,reset=False):
    with transaction(uid) as u:
        old=restrictions(u);new={} if reset else dict(old)
        for key,val in changes.items():
            if val is None:continue
            if key=="allergens":new[key]=sorted(set(new.get(key,[]))|{allergen(x) for x in val})
            elif key=="max_total":new[key]=max(1,min(int(val),u.budget))
            elif key=="diet" and val in ALLOWED:new[key]=val
            elif key=="taste" and val in ("sweet","savory"):new[key]=val
            elif key in {"max_eta","min_spice","max_spice"}:new[key]=int(val)
        if new!=old:
            u.restrictions=json.dumps(new);u.cart_revision+=1;u.save(only=[User.restrictions,User.cart_revision])
        return new

def reset_conversation(uid):
    """Clear transient preferences/approval while retaining cart and stated safety limits."""
    with transaction(uid) as u:
        old=restrictions(u)
        u.restrictions=json.dumps({k:old[k] for k in ("diet","allergens") if k in old})
        u.chat_state="{}";u.cart_revision+=1
        u.save(only=[User.restrictions,User.chat_state,User.cart_revision])
        return {"ok":True}

def update_profile(uid,profile):
    with transaction(uid) as u:
        lat,lng=CITIES[profile.city]
        for key in ("city","diet","budget"):setattr(u,key,getattr(profile,key))
        u.allergens=json.dumps(profile.allergens)
        u.address=profile.address or f"{profile.city}, India (city-centre estimate)"
        u.lat=profile.lat if profile.lat is not None else lat;u.lng=profile.lng if profile.lng is not None else lng
        u.cart_revision+=1;u.restrictions="{}";u.chat_state="{}";u.save()
        return public_profile(u)

def make_confirmation(u,cart,stage):
    token=secrets.token_urlsafe(32);expiry=time.time()+TTL
    Confirmation.create(digest=digest(token),user=u.id,revision=u.cart_revision,
                        snapshot=json.dumps(cart,sort_keys=True),expires_at=expiry,stage=stage)
    return token,expiry

def preview_order(uid,max_total=None):
    with transaction(uid) as u:
        cart=cart_data(u)
        if not cart["items"]:fail("EMPTY_CART","Add something to the cart first.")
        validate_cart(u,[(r.dish,r.quantity) for r in CartItem.select().where(CartItem.user==uid)],max_total)
        Confirmation.update(used=True).where((Confirmation.user==uid)&(Confirmation.used==False)).execute()
        token,expiry=make_confirmation(u,cart,1)
        return {"ok":True,"confirmation_id":token,"expires_at":expiry,"cart":cart,"total":cart["total"],
                "address":u.address,"requires_additional_confirmation":cart["total"]>2000,
                "message":"Show the complete cart and await explicit user approval."}

def place_order(uid,confirmation_id):
    with transaction(uid) as u:
        c=Confirmation.get_or_none((Confirmation.digest==digest(confirmation_id))&(Confirmation.user==uid))
        if not c or c.used or c.expires_at<=time.time() or c.revision!=u.cart_revision:
            fail("INVALID_CONFIRMATION","Confirmation invalid, expired, used, or stale. Preview again.")
        cart=cart_data(u)
        if json.dumps(cart,sort_keys=True)!=c.snapshot:fail("CART_CHANGED","Cart changed. Preview again.")
        rows=[(r.dish,r.quantity) for r in CartItem.select().where(CartItem.user==uid)]
        if not rows:fail("EMPTY_CART","Cart is empty.")
        validate_cart(u,rows)
        c.used=True;c.save(only=[Confirmation.used])
        if cart["total"]>2000 and c.stage==1:
            token,expiry=make_confirmation(u,cart,2)
            return {"ok":False,"error":"ADDITIONAL_CONFIRMATION_REQUIRED","confirmation_id":token,
                    "expires_at":expiry,"cart":cart,"total":cart["total"],"requires_additional_confirmation":True,
                    "message":"Order exceeds INR 2,000. Ask for explicit approval AGAIN before using this new ID."}
        now=time.time()
        o=Order.create(id="TG-"+secrets.token_hex(5).upper(),user=uid,status="PLACED",snapshot=json.dumps(cart),
                       total=cart["total"],address=u.address,created_at=now,updated_at=now)
        OrderEvent.create(order=o.id,status="PLACED",timestamp=now)
        CartItem.delete().where(CartItem.user==uid).execute()
        u.cart_revision+=1;u.restrictions="{}";u.save(only=[User.cart_revision,User.restrictions])
        return {"ok":True,**order_data(o)}

def advance(o,now=None):
    if o.status in {"CANCELLED","DELIVERED"}:return
    now=now or time.time();target=min(len(STAGES)-1,int((now-o.created_at)//STEP));index=STAGES.index(o.status)
    for status in STAGES[index+1:target+1]:
        stamp=o.created_at+STAGES.index(status)*STEP
        OrderEvent.get_or_create(order=o.id,status=status,defaults={"timestamp":stamp})
        o.status=status;o.updated_at=stamp
    if target>index:o.save(only=[Order.status,Order.updated_at])

def order_data(o):
    return {"order_id":o.id,"id":o.id,"status":o.status,"total":o.total,"currency":"INR",
            "items":json.loads(o.snapshot)["items"],"address":o.address,"created_at":o.created_at,
            "timeline":[{"status":e.status,"timestamp":e.timestamp} for e in o.events.order_by(OrderEvent.timestamp)],
            "cancellable":o.status in {"PLACED","ACCEPTED"}}

def track_order(uid,order_id=None):
    with transaction(uid):
        q=Order.select().where(Order.user==uid)
        o=q.where(Order.id==order_id).first() if order_id else q.order_by(Order.created_at.desc()).first()
        if not o:fail("NOT_FOUND","No order with that ID in your account.")
        advance(o);return {"ok":True,**order_data(o)}

def cancel_order(uid,order_id):
    with transaction(uid):
        o=Order.get_or_none((Order.id==order_id)&(Order.user==uid))
        if not o:fail("NOT_FOUND","No order with that ID in your account.")
        advance(o)
        if o.status not in {"PLACED","ACCEPTED"}:fail("CANNOT_CANCEL","Preparation has already started.")
        o.status="CANCELLED";o.updated_at=time.time();o.save()
        OrderEvent.create(order=o.id,status=o.status,timestamp=o.updated_at)
        return {"ok":True,**order_data(o)}

def list_orders(uid):
    with transaction(uid):
        rows=list(Order.select().where(Order.user==uid).order_by(Order.created_at.desc()).limit(20))
        for o in rows:advance(o)
        return {"ok":True,"orders":[order_data(o) for o in rows]}

