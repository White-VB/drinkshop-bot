import os, json, asyncpg
_pool=None

COLS="id,name,description,price,quantity,photo,award,category,subcategory"

async def init_db(products):
    global _pool
    _pool=await asyncpg.create_pool(os.environ["DATABASE_URL"])
    async with _pool.acquire() as c:
        await c.execute("""CREATE TABLE IF NOT EXISTS products(
          id SERIAL PRIMARY KEY,name TEXT NOT NULL,description TEXT NOT NULL,price NUMERIC NOT NULL,
          quantity INTEGER NOT NULL DEFAULT 0,photo TEXT,award TEXT,category TEXT NOT NULL,subcategory TEXT)""")
        await c.execute("""CREATE TABLE IF NOT EXISTS orders(
          id BIGSERIAL PRIMARY KEY,user_id BIGINT,username TEXT,details TEXT,items TEXT,total NUMERIC,
          created_at TIMESTAMPTZ DEFAULT NOW())""")
        await c.execute("""CREATE TABLE IF NOT EXISTS users(
          user_id BIGINT PRIMARY KEY,username TEXT,first_seen TIMESTAMPTZ DEFAULT NOW())""")
        await c.execute("""CREATE TABLE IF NOT EXISTS support_messages(
          id BIGSERIAL PRIMARY KEY,user_id BIGINT NOT NULL,username TEXT,message TEXT NOT NULL,
          created_at TIMESTAMPTZ DEFAULT NOW(),replied BOOLEAN NOT NULL DEFAULT FALSE)""")
        # Reține produsele eliminate/redenumite, ca să nu fie reimportate din products.py la restart.
        await c.execute("CREATE TABLE IF NOT EXISTS deleted_products(name TEXT PRIMARY KEY)")
        # Migrare: coloane noi (sigur de rulat de mai multe ori)
        await c.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'nou'")
        await c.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS items_json JSONB")
        await c.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS confirmed_at TIMESTAMPTZ")
        await c.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS settled BOOLEAN NOT NULL DEFAULT FALSE")
        # Corecții de date, aplicate o singură dată (modificările ulterioare cu /edit rămân).
        await c.execute("CREATE TABLE IF NOT EXISTS migrations(name TEXT PRIMARY KEY)")
        async with c.transaction():
            first=await c.fetchval(
                "INSERT INTO migrations(name) VALUES('muscat_demisec') ON CONFLICT DO NOTHING RETURNING name")
            if first:
                old_desc="Spumant dulce și parfumat, cu bule fine. Pentru cine iubește vinurile dulci și aromate, ideal alături de prăjituri și fructe.\n🍃 Arome: struguri muscat, piersică, flori de tei, miere."
                new_desc="Spumant demisec parfumat, cu bule fine și o dulceață moderată. Pentru cine iubește vinurile aromate, ideal alături de prăjituri și fructe.\n🍃 Arome: struguri muscat, piersică, flori de tei, miere."
                await c.execute("""UPDATE products SET subcategory='Demisec',
                    description=CASE WHEN description=$2 THEN $3 ELSE description END
                    WHERE name=$1""","Vinăria din Vale Muscat",old_desc,new_desc)
        async with c.transaction():
            first=await c.fetchval(
                "INSERT INTO migrations(name) VALUES('vinuri_rose') ON CONFLICT DO NOTHING RETURNING name")
            if first:
                await c.execute("""UPDATE products SET subcategory='Rosé'
                    WHERE category='wine' AND name = ANY($1::text[])""",["7 Coline Rosé","Apriori Rosé Demisec"])
        # Import inițial din products.py. Produsele deja existente nu sunt suprascrise:
        # astfel modificările făcute cu /edit și ștergerile cu /delete rămân permanente.
        for name,desc,price,qty,photo,award,cat,sub in products:
            deleted=await c.fetchval("SELECT 1 FROM deleted_products WHERE name=$1",name)
            if deleted:
                continue
            row=await c.fetchrow("SELECT id FROM products WHERE name=$1",name)
            if row:
                await c.execute("UPDATE products SET photo=COALESCE(photo,$2) WHERE id=$1",row["id"],photo)
            else:
                await c.execute("""INSERT INTO products(name,description,price,quantity,photo,award,category,subcategory)
                  VALUES($1,$2,$3,$4,$5,$6,$7,$8)""",name,desc,price,qty,photo,award,cat,sub)

# ---------- Utilizatori ----------
async def upsert_user(uid,username):
    async with _pool.acquire() as c:
        await c.execute("""INSERT INTO users(user_id,username) VALUES($1,$2)
          ON CONFLICT (user_id) DO UPDATE SET username=EXCLUDED.username""",uid,username or "")

async def all_user_ids():
    async with _pool.acquire() as c:
        return [r["user_id"] for r in await c.fetch("SELECT user_id FROM users")]

async def user_stats():
    async with _pool.acquire() as c:
        total=await c.fetchval("SELECT COUNT(*) FROM users")
        buyers=await c.fetchval("SELECT COUNT(DISTINCT user_id) FROM orders WHERE status='confirmat'")
        repeat=await c.fetchval("SELECT COUNT(*) FROM (SELECT user_id FROM orders WHERE status='confirmat' GROUP BY user_id HAVING COUNT(*)>1) t")
    return total,buyers,repeat

# ---------- Produse ----------
async def list_products(cat,sub=None):
    async with _pool.acquire() as c:
        if sub: rows=await c.fetch(f"SELECT {COLS} FROM products WHERE category=$1 AND subcategory=$2 AND quantity>0 ORDER BY name",cat,sub)
        else: rows=await c.fetch(f"SELECT {COLS} FROM products WHERE category=$1 AND quantity>0 ORDER BY name",cat)
    return [tuple(r) for r in rows]

async def list_all_products():
    async with _pool.acquire() as c:
        rows=await c.fetch(f"""SELECT {COLS} FROM products ORDER BY
          CASE category WHEN 'sparkling' THEN 1 WHEN 'wine' THEN 2 WHEN 'spirits' THEN 3 WHEN 'drinks' THEN 4 ELSE 5 END, subcategory NULLS LAST, name""")
    return [tuple(r) for r in rows]

async def get_product(pid):
    async with _pool.acquire() as c:
        r=await c.fetchrow(f"SELECT {COLS} FROM products WHERE id=$1",pid)
    return tuple(r) if r else None

async def search_products(text):
    async with _pool.acquire() as c:
        rows=await c.fetch(f"SELECT {COLS} FROM products WHERE name ILIKE $1 ORDER BY name LIMIT 20",f"%{text}%")
    return [tuple(r) for r in rows]

async def low_stock(limit=5):
    async with _pool.acquire() as c:
        rows=await c.fetch(f"SELECT {COLS} FROM products WHERE quantity<=$1 ORDER BY quantity,name",limit)
    return [tuple(r) for r in rows]

async def set_stock(pid,qty):
    async with _pool.acquire() as c:
        r=await c.fetchrow("UPDATE products SET quantity=$2 WHERE id=$1 RETURNING name,quantity",pid,qty)
    return (r["name"],r["quantity"]) if r else None

async def add_stock(pid,delta):
    async with _pool.acquire() as c:
        r=await c.fetchrow("UPDATE products SET quantity=GREATEST(quantity+$2,0) WHERE id=$1 RETURNING name,quantity",pid,delta)
    return (r["name"],r["quantity"]) if r else None

async def set_price(pid,price):
    async with _pool.acquire() as c:
        r=await c.fetchrow("UPDATE products SET price=$2 WHERE id=$1 RETURNING name,price",pid,price)
    return (r["name"],r["price"]) if r else None

async def update_product_field(pid,field,value):
    """Actualizează un singur câmp permis și întoarce (nume_câmp, valoare)."""
    allowed={"name":"name","description":"description","price":"price","quantity":"quantity",
             "category":"category","subcategory":"subcategory","award":"award"}
    column=allowed.get(field)
    if not column:
        raise ValueError("Câmp nepermis")
    async with _pool.acquire() as c:
        async with c.transaction():
            old_name=await c.fetchval("SELECT name FROM products WHERE id=$1 FOR UPDATE",pid)
            if old_name is None:
                return None
            row=await c.fetchrow(f"UPDATE products SET {column}=$2 WHERE id=$1 RETURNING name,{column}",pid,value)
            if field == "name" and old_name != value:
                await c.execute("INSERT INTO deleted_products(name) VALUES($1) ON CONFLICT DO NOTHING",old_name)
    return (column,row[column]) if row else None


async def delete_product(pid):
    """Șterge produsul și împiedică reimportarea lui automată la restart."""
    async with _pool.acquire() as c:
        async with c.transaction():
            row=await c.fetchrow("DELETE FROM products WHERE id=$1 RETURNING id,name",pid)
            if row:
                await c.execute("INSERT INTO deleted_products(name) VALUES($1) ON CONFLICT DO NOTHING",row["name"])
    return bool(row)


async def set_photo(pid,photo):
    async with _pool.acquire() as c: await c.execute("UPDATE products SET photo=$2 WHERE id=$1",pid,photo)

async def add_product(name,description,price,quantity,category,subcategory=None,photo=None,award=None):
    """Adaugă un produs din Telegram și întoarce rândul creat."""
    async with _pool.acquire() as c:
        r=await c.fetchrow(
          f"INSERT INTO products(name,description,price,quantity,photo,award,category,subcategory) "
          f"VALUES($1,$2,$3,$4,$5,$6,$7,$8) RETURNING {COLS}",
          name,description,price,quantity,photo,award,category,subcategory)
    return tuple(r) if r else None

async def save_support_message(uid,username,message):
    async with _pool.acquire() as c:
        return await c.fetchval(
          "INSERT INTO support_messages(user_id,username,message) VALUES($1,$2,$3) RETURNING id",
          uid,username or "",message)

async def unread_support_messages(limit=30):
    async with _pool.acquire() as c:
        rows=await c.fetch("""SELECT id,user_id,username,message,created_at FROM support_messages
          WHERE replied=FALSE ORDER BY id LIMIT $1""",limit)
    return [tuple(r) for r in rows]

async def mark_support_replied(message_id):
    async with _pool.acquire() as c:
        return await c.execute("UPDATE support_messages SET replied=TRUE WHERE id=$1",message_id)

# ---------- Comenzi ----------
def _items(v):
    if not v: return []
    return json.loads(v) if isinstance(v,str) else v

async def create_order(uid,username,details,lines,total,items):
    async with _pool.acquire() as c:
        return await c.fetchval(
          "INSERT INTO orders(user_id,username,details,items,total,items_json) VALUES($1,$2,$3,$4,$5,$6::jsonb) RETURNING id",
          uid,username,details,"\n".join(lines),total,json.dumps(items))

async def confirm_order(oid):
    """Confirmă comanda și scade stocul. Returnează (rezultat, comandă, avertismente)."""
    async with _pool.acquire() as c:
        async with c.transaction():
            o=await c.fetchrow("SELECT id,user_id,total,items_json,status FROM orders WHERE id=$1 FOR UPDATE",oid)
            if not o: return "missing",None,[]
            if o["status"]!="nou": return "already",o,[]
            items=_items(o["items_json"])
            missing=[]
            for it in items:
                r=await c.fetchrow("SELECT quantity FROM products WHERE id=$1 FOR UPDATE",it["id"])
                stock=r["quantity"] if r else 0
                if stock<it["qty"]:
                    missing.append(f"{it['name']}: în stoc {stock}, comandat {it['qty']}")
            if missing:
                return "nostock",o,missing
            for it in items:
                await c.execute("UPDATE products SET quantity=quantity-$2 WHERE id=$1",it["id"],it["qty"])
            await c.execute("UPDATE orders SET status='confirmat',confirmed_at=NOW() WHERE id=$1",oid)
    return "ok",o,[]

async def reject_order(oid):
    async with _pool.acquire() as c:
        return await c.fetchval("UPDATE orders SET status='respins' WHERE id=$1 AND status='nou' RETURNING user_id",oid)

async def cancel_order(oid):
    """Anulează o comandă confirmată (ex. clientul a refuzat la livrare) și readuce produsele în stoc."""
    async with _pool.acquire() as c:
        async with c.transaction():
            o=await c.fetchrow("SELECT id,user_id,status,settled,items_json,total FROM orders WHERE id=$1 FOR UPDATE",oid)
            if not o: return "missing",None
            if o["status"]!="confirmat": return "notconfirmed",o
            if o["settled"]: return "settled",o
            for it in _items(o["items_json"]):
                await c.execute("UPDATE products SET quantity=quantity+$2 WHERE id=$1",it["id"],it["qty"])
            await c.execute("UPDATE orders SET status='anulat' WHERE id=$1",oid)
    return "ok",o

async def pending_orders():
    async with _pool.acquire() as c:
        rows=await c.fetch("""SELECT id,items,total,details FROM orders
          WHERE status='nou' AND items_json IS NOT NULL ORDER BY id""")
    return [tuple(r) for r in rows]

async def pending_count():
    async with _pool.acquire() as c:
        return await c.fetchval("SELECT COUNT(*) FROM orders WHERE status='nou' AND items_json IS NOT NULL")

async def recent_orders(limit=15):
    async with _pool.acquire() as c:
        rows=await c.fetch("SELECT id,status,total,username,created_at,settled FROM orders ORDER BY id DESC LIMIT $1",limit)
    return [tuple(r) for r in rows]

async def unsettled_orders():
    async with _pool.acquire() as c:
        rows=await c.fetch("""SELECT id,items_json,total,confirmed_at FROM orders
          WHERE status='confirmat' AND settled=FALSE ORDER BY confirmed_at""")
    return [(r["id"],_items(r["items_json"]),r["total"],r["confirmed_at"]) for r in rows]

async def mark_settled(cutoff_ts):
    async with _pool.acquire() as c:
        rows=await c.fetch("""UPDATE orders SET settled=TRUE WHERE status='confirmat' AND settled=FALSE
          AND confirmed_at <= to_timestamp($1::double precision) RETURNING id""",float(cutoff_ts))
    return len(rows)

async def get_order(oid):
    async with _pool.acquire() as c:
        r=await c.fetchrow("""SELECT id,user_id,username,status,items,total,details,created_at
          FROM orders WHERE id=$1""",oid)
    return dict(r) if r else None

async def sales_orders(days=None):
    """Comenzi decontate: None -> toate, 0 -> azi (ora Moldovei), altfel ultimele N zile."""
    where="status='confirmat'"
    args=[]
    if days==0:
        where+=" AND confirmed_at >= (date_trunc('day', NOW() AT TIME ZONE 'Europe/Chisinau') AT TIME ZONE 'Europe/Chisinau')"
    elif days is not None:
        where+=" AND confirmed_at >= NOW() - make_interval(days => $1)"
        args.append(days)
    async with _pool.acquire() as c:
        rows=await c.fetch(f"SELECT id,items_json,total,confirmed_at FROM orders WHERE {where} ORDER BY confirmed_at",*args)
    return [(r["id"],_items(r["items_json"]),r["total"],r["confirmed_at"]) for r in rows]

async def export_orders():
    async with _pool.acquire() as c:
        rows=await c.fetch("""SELECT id,created_at,status,settled,username,details,items,total,confirmed_at
          FROM orders ORDER BY id""")
    return [tuple(r) for r in rows]
