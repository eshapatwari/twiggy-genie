"""Authenticated shared-cart invitations. Guests never place or edit the host cart."""
import secrets
import time
from . import commerce as c
from .db import CartItem, Dish, GroupLine, GroupOrder, User, connection, transaction, digest


def lookup(code):
    if not code or len(code)>80:c.fail("INVALID_INVITE", "Invalid or expired group invitation.")
    group=GroupOrder.get_or_none(GroupOrder.invite_digest==digest(code))
    if not group or group.expires_at<=time.time():c.fail("INVALID_INVITE", "Invalid or expired group invitation.")
    return group


def ensure_open(group):
    if group.status!="OPEN":c.fail("GROUP_CLOSED", "The host has already moved this group into their cart.")


def get_rows(group):
    return list(GroupLine.select().where(GroupLine.group==group.id).order_by(GroupLine.id))


def city_check(guest,owner):
    if guest.city!=owner.city:c.fail("CITY_MISMATCH",f"This group delivers in {owner.city}. Set your profile to that city first.")


def projection(group, owner, uid):
    rows=get_rows(group)
    items=[{**c.dish_data(owner,row.dish,quantity=row.quantity),"mine":row.contributor_id==uid} for row in rows]
    total=sum(i["line_total"] for i in items)
    return {"ok":True,"city":owner.city,"status":group.status,"host":uid==owner.id,"expires_at":group.expires_at,
            "items":items,"total":total,"combined_total":(total if group.status=="OPEN" else 0)+c.cart_data(owner)["total"],"budget":c.cap(owner),
            "contributors":len({r.contributor_id for r in rows})}


def create(uid):
    code=secrets.token_urlsafe(32)
    with transaction(uid) as owner:
        group=GroupOrder.create(id=secrets.token_hex(16),invite_digest=digest(code),owner=uid,expires_at=time.time()+86400)
        return {**projection(group,owner,uid),"invite":code}


def view(uid,code):
    with connection():
        group=lookup(code);owner=group.owner;guest=User.get_by_id(uid);city_check(guest,owner)
        return projection(group,owner,uid)


def menu(uid,code,query=None):
    with connection():
        group=lookup(code);ensure_open(group);owner=group.owner;guest=User.get_by_id(uid);city_check(guest,owner)
        rows=get_rows(group)
        combined=c.cart_data(owner)["total"]+sum(row.dish.price*row.quantity for row in rows)
        own=sum(row.dish.price*row.quantity for row in rows if row.contributor_id==uid)
        remaining=min(c.cap(owner)-combined,c.cap(guest)-own)
        if remaining<=0:return {"ok":True,"dishes":[],"remaining":0}
        result=c.search_restaurants(owner.id,dish_name=query or None,max_total=remaining,limit=30)
        dishes=[]
        for item in result["dishes"]:
            dish=Dish.get_by_id(item["dish_id"])
            if not c.permitted(guest,dish,dish.restaurant):dishes.append(item)
        return {"ok":True,"dishes":dishes[:12],"remaining":remaining}


def proposed_cart(owner,rows):
    quantities={row.dish_id:row.quantity for row in CartItem.select().where(CartItem.user==owner.id)}
    for dish_id,quantity in rows:
        quantities[dish_id]=quantities.get(dish_id,0)+quantity
    if any(quantity>99 for quantity in quantities.values()):c.fail("INVALID_QUANTITY","Maximum 99 units per dish.")
    proposed=[(Dish.get_by_id(dish_id),quantity) for dish_id,quantity in quantities.items()]
    c.validate_cart(owner,proposed)
    return proposed


def set_item(uid,code,dish_id,quantity):
    with connection():owner_id=lookup(code).owner_id
    with transaction(owner_id) as owner:
        group=lookup(code);ensure_open(group)
        guest=User.get_by_id(uid);city_check(guest,owner)
        current=get_rows(group)
        existing=next((r for r in current if r.contributor_id==uid and r.dish_id==dish_id),None)
        if quantity==0:
            if existing:existing.delete_instance()
            return projection(group,owner,uid)
        dish=Dish.get_or_none(Dish.id==dish_id)
        if not dish:c.fail("NOT_FOUND","Dish not found.")
        reason=c.permitted(guest,dish,dish.restaurant)
        if reason:c.fail(reason,"Dish conflicts with your food preferences.")
        rest=[r for r in current if not (r.contributor_id==uid and r.dish_id==dish_id)]
        personal=[(r.dish,r.quantity) for r in rest if r.contributor_id==uid]+[(dish,quantity)]
        c.validate_cart(guest,personal)
        proposed_cart(owner,[(r.dish_id,r.quantity) for r in rest]+[(dish.id,quantity)])
        if existing:
            existing.quantity=quantity;existing.save(only=[GroupLine.quantity])
        else:GroupLine.create(group=group.id,contributor=uid,dish=dish.id,quantity=quantity)
        return projection(group,owner,uid)


def import_cart(uid,code):
    # Only the owner may import. Lock the same owner row as all normal cart writes.
    with transaction(uid) as owner:
        group=lookup(code)
        if group.owner_id!=uid:c.fail("FORBIDDEN","Only the group host can review and import the shared cart.")
        ensure_open(group);rows=get_rows(group)
        if not rows:c.fail("EMPTY_CART","No group dishes have been added.")
        by_guest={}
        for row in rows:by_guest.setdefault(row.contributor_id,[]).append((row.dish,row.quantity))
        for guest_id,items in by_guest.items():
            guest=User.get_by_id(guest_id);city_check(guest,owner);c.validate_cart(guest,items)
        proposed=proposed_cart(owner,[(row.dish_id,row.quantity) for row in rows])
        CartItem.delete().where(CartItem.user==uid).execute()
        for dish,quantity in proposed:CartItem.create(user=uid,dish=dish.id,quantity=quantity)
        owner.cart_revision+=1;owner.save(only=[User.cart_revision])
        group.status="IMPORTED";group.save(only=[GroupOrder.status])
        return {"ok":True,"cart":c.cart_data(owner),"message":"Shared selections added to the host cart. Review and confirm normally."}
