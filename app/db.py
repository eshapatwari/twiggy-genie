"""Portable relational persistence. SQLite for local dev, PostgreSQL for deploy."""
import hashlib
import json
import os
import secrets
import time
from contextlib import contextmanager
from pathlib import Path

from peewee import (
    AutoField, BooleanField, CharField, FloatField, ForeignKeyField, IntegerField,
    Model, SqliteDatabase, TextField, IntegrityError,
)
from playhouse.psycopg3_ext import Psycopg3Database

ROOT = Path(__file__).resolve().parents[1]
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
if DATABASE_URL:
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)
    db = Psycopg3Database(DATABASE_URL)
else:
    db = SqliteDatabase(os.getenv("SQLITE_PATH", str(ROOT / "twiggy.sqlite3")),
                        pragmas={"journal_mode": "wal", "foreign_keys": 1, "busy_timeout": 10000})

CITIES = {
    "Bengaluru": (12.9716, 77.5946), "Mumbai": (19.0760, 72.8777),
    "Delhi": (28.6139, 77.2090), "Hyderabad": (17.3850, 78.4867),
    "Chennai": (13.0827, 80.2707), "Pune": (18.5204, 73.8567),
}


class Base(Model):
    class Meta:
        database = db


class User(Base):
    id = CharField(primary_key=True)
    email = CharField(unique=True)
    password_hash = TextField(default="")
    name = CharField(default="Foodie")
    city = CharField()
    address = TextField()
    lat = FloatField()
    lng = FloatField()
    diet = CharField()
    allergens = TextField(default="[]")
    budget = IntegerField(default=500)
    cart_revision = IntegerField(default=0)
    # A user's active optional order-specific restrictions; never relax profile.
    restrictions = TextField(default="{}")
    chat_state = TextField(default="{}")


class Session(Base):
    digest = CharField(primary_key=True)
    user = ForeignKeyField(User, backref="sessions", on_delete="CASCADE")
    expires_at = FloatField()


class Restaurant(Base):
    id = CharField(primary_key=True)
    name = CharField()
    city = CharField(index=True)
    cuisine = CharField()
    description = TextField()
    lat = FloatField()
    lng = FloatField()
    rating = FloatField()
    open_hours = CharField()
    is_open = BooleanField()
    price_band = IntegerField()


class Dish(Base):
    id = CharField(primary_key=True)
    restaurant = ForeignKeyField(Restaurant, backref="dishes", on_delete="CASCADE")
    name = CharField(index=True)
    veg_type = CharField()
    jain_friendly = BooleanField()
    spice_level = IntegerField()
    allergens = TextField()
    price = IntegerField()
    prep_minutes = IntegerField()
    rating = FloatField()


class CartItem(Base):
    user = ForeignKeyField(User, backref="cart_items", on_delete="CASCADE")
    dish = ForeignKeyField(Dish, on_delete="RESTRICT")
    quantity = IntegerField()
    class Meta:
        indexes = ((("user", "dish"), True),)


class Confirmation(Base):
    digest = CharField(primary_key=True)
    user = ForeignKeyField(User, on_delete="CASCADE")
    revision = IntegerField()
    snapshot = TextField()
    expires_at = FloatField()
    stage = IntegerField(default=1)
    used = BooleanField(default=False)


class Order(Base):
    id = CharField(primary_key=True)
    user = ForeignKeyField(User, backref="orders", on_delete="CASCADE")
    status = CharField(default="PLACED")
    snapshot = TextField()
    total = IntegerField()
    address = TextField()
    created_at = FloatField()
    updated_at = FloatField()


class OrderEvent(Base):
    order = ForeignKeyField(Order, backref="events", on_delete="CASCADE")
    status = CharField()
    timestamp = FloatField()
    class Meta:
        indexes = ((("order", "status"), True),)


class GroupOrder(Base):
    id = CharField(primary_key=True)
    invite_digest = CharField(unique=True)
    owner = ForeignKeyField(User, on_delete="CASCADE")
    expires_at = FloatField()
    status = CharField(default="OPEN")


class GroupLine(Base):
    group = ForeignKeyField(GroupOrder, on_delete="CASCADE")
    contributor = ForeignKeyField(User, on_delete="CASCADE")
    dish = ForeignKeyField(Dish, on_delete="RESTRICT")
    quantity = IntegerField()
    class Meta:
        indexes = ((("group", "contributor", "dish"), True),)


MODELS = [User, Session, Restaurant, Dish, CartItem, Confirmation, Order, OrderEvent, GroupOrder, GroupLine]


@contextmanager
def connection():
    opened = db.is_closed()
    if opened:
        db.connect(reuse_if_open=True)
    try:
        yield
    finally:
        if opened and not db.is_closed():
            db.close()


@contextmanager
def transaction(user_id=None):
    """Serialize mutations for a user: DB row lock in Postgres, write lock in SQLite."""
    with connection():
        with (db.atomic("IMMEDIATE") if isinstance(db, SqliteDatabase) else db.atomic()):
            user = None
            if user_id is not None:
                query = User.select().where(User.id == user_id)
                if not isinstance(db, SqliteDatabase):
                    query = query.for_update()
                user = query.get()
            yield user


def init_db():
    with connection():
        db.create_tables(MODELS, safe=True)
        with db.atomic():
            if Restaurant.select().count() == 0:
                restaurants = json.loads((ROOT / "data" / "restaurants.json").read_text(encoding="utf-8"))
                Restaurant.insert_many(restaurants).execute()
            if Dish.select().count() == 0:
                dishes = json.loads((ROOT / "data" / "dishes.json").read_text(encoding="utf-8"))
                for dish in dishes:
                    dish["restaurant"] = dish.pop("restaurant_id")
                    dish["allergens"] = json.dumps(dish["allergens"])
                for i in range(0, len(dishes), 100):
                    Dish.insert_many(dishes[i:i + 100]).execute()


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def hash_password(password):
    salt = secrets.token_hex(16)
    value = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex()
    return f"{salt}:{value}"


def verify_password(password, stored):
    if not stored or ":" not in stored:
        return False
    salt, value = stored.split(":", 1)
    actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex()
    return secrets.compare_digest(actual, value)


def issue_token(user):
    token = secrets.token_urlsafe(32)
    with connection():
        Session.create(digest=digest(token), user=user.id, expires_at=time.time() + 7 * 86400)
    return token


def authenticated_id(token):
    if not token or len(token) > 256:
        return None
    with connection():
        row = Session.get_or_none((Session.digest == digest(token)) & (Session.expires_at > time.time()))
        return row.user_id if row else None


def public_profile(user):
    return {"id": user.id, "name": user.name, "email": user.email,
            "city": user.city, "address": user.address, "lat": user.lat, "lng": user.lng,
            "diet": user.diet, "allergens": json.loads(user.allergens), "budget": user.budget}


def create_user(profile, email=None, password=None, name=None):
    uid = secrets.token_hex(16)
    city = profile.city
    lat, lng = CITIES[city]
    with connection():
        user = User.create(id=uid, email=email or f"eval-{uid}@example.invalid",
                           password_hash=hash_password(password) if password else "",
                           name=name or "Foodie", city=city,
                           address=profile.address or f"{city}, India (city-centre estimate)",
                           lat=profile.lat if profile.lat is not None else lat,
                           lng=profile.lng if profile.lng is not None else lng,
                           diet=profile.diet, allergens=json.dumps(profile.allergens),
                           budget=profile.budget)
    return user
