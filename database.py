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

async def sales_orders(days):
    """Comenzi confirmate: days=0 -> azi (ora Moldovei), altfel ultimele N zile."""
    async with _pool.acquire() as c:
        if days<=0:
            rows=await c.fetch("""SELECT id,items_json,total,confirmed_at FROM orders WHERE status='confirmat'
              AND confirmed_at >= (date_trunc('day', NOW() AT TIME ZONE 'Europe/Chisinau') AT TIME ZONE 'Europe/Chisinau')
              ORDER BY confirmed_at""")
        else:
            rows=await c.fetch("""SELECT id,items_json,total,confirmed_at FROM orders WHERE status='confirmat'
              AND confirmed_at >= NOW() - make_interval(days => $1) ORDER BY confirmed_at""",days)
    return [(r["id"],_items(r["items_json"]),r["total"],r["confirmed_at"]) for r in rows]

async def export_orders():
    async with _pool.acquire() as c:
        rows=await c.fetch("""SELECT id,created_at,status,settled,username,details,items,total,confirmed_at
          FROM orders ORDER BY id""")
    return [tuple(r) for r in rows]
