"""分批领用、改型续领与补领单的器材配发领域。

业务规则（与运营口径对应）：

- 一套器材允许分批领取；活动修改型号需求后，后续仍可继续领取。
- 每次补领用“已领实物 + 套内余货”重新配齐当前需求，能复用一件余货就少出库一件。
- 签收单保存当时的配发快照，回读始终按当时配法，不随后续改型变化。
- 改需求与补领并发：先签收的实物算作已领；旧补领单若仍配得齐且不会多发则照单签收，
  否则停用（deactivated）。
- 补领重试不重复出库：同一补领单重复提交/重复签收都不会二次占用库存。
- 活动结束后，最后一件实物退回、整套到齐才腾出整套库存（kit 可再次整套发放）。
"""
import json

from ..codec import encode
from ..errors import ServiceError
from ..storage import CommittedRejection
from .validation import instant, integer, number_map, one_of, token

# 实物生命周期：stock 在库可发 / issued 已签收领用 / retired 报废。
PIECE_STATES = ("stock", "issued", "retired")
# 补领单生命周期：pending 待签收 / signed 已签收 / deactivated 停用。
ORDER_STATES = ("pending", "signed", "deactivated")
ACTIVITY_STATES = ("open", "closed")


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS kit_claim_activities(
            activity_id TEXT PRIMARY KEY,
            audience TEXT NOT NULL,
            kit_quantity INTEGER NOT NULL CHECK(kit_quantity > 0),
            status TEXT NOT NULL CHECK(status IN ('open','closed')),
            created_at INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS kit_claim_need_revisions(
            activity_id TEXT NOT NULL,
            revision INTEGER NOT NULL CHECK(revision > 0),
            required TEXT NOT NULL,
            published_at INTEGER NOT NULL,
            PRIMARY KEY(activity_id, revision),
            FOREIGN KEY(activity_id) REFERENCES kit_claim_activities(activity_id)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS kit_claim_pieces(
            piece_id TEXT PRIMARY KEY,
            activity_id TEXT NOT NULL,
            kit_seq INTEGER NOT NULL CHECK(kit_seq > 0),
            model TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('stock','issued','retired')),
            held_by_order TEXT,
            ever_issued INTEGER NOT NULL DEFAULT 0 CHECK(ever_issued IN (0,1)),
            updated_at INTEGER NOT NULL,
            UNIQUE(activity_id, piece_id),
            FOREIGN KEY(activity_id) REFERENCES kit_claim_activities(activity_id)
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS kit_claim_pieces_pool
        ON kit_claim_pieces(activity_id, state, model)
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS kit_claim_kits(
            activity_id TEXT NOT NULL,
            kit_seq INTEGER NOT NULL CHECK(kit_seq > 0),
            released INTEGER NOT NULL CHECK(released IN (0,1)),
            PRIMARY KEY(activity_id, kit_seq),
            FOREIGN KEY(activity_id) REFERENCES kit_claim_activities(activity_id)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS kit_claim_orders(
            order_id TEXT PRIMARY KEY,
            activity_id TEXT NOT NULL,
            audience TEXT NOT NULL,
            need_revision INTEGER NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('pending','signed','deactivated')),
            shortage TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            signed_at INTEGER,
            UNIQUE(activity_id, order_id),
            FOREIGN KEY(activity_id) REFERENCES kit_claim_activities(activity_id),
            FOREIGN KEY(activity_id, need_revision)
                REFERENCES kit_claim_need_revisions(activity_id, revision)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS kit_claim_order_pieces(
            order_id TEXT NOT NULL,
            piece_id TEXT NOT NULL,
            model TEXT NOT NULL,
            reused INTEGER NOT NULL CHECK(reused IN (0,1)),
            line_no INTEGER NOT NULL CHECK(line_no > 0),
            PRIMARY KEY(order_id, piece_id),
            FOREIGN KEY(order_id) REFERENCES kit_claim_orders(order_id),
            FOREIGN KEY(piece_id) REFERENCES kit_claim_pieces(piece_id)
        )
    """)


# --------------------------------------------------------------------------- #
# 读取辅助
# --------------------------------------------------------------------------- #
def _activity(db, activity_id):
    row = db.execute("SELECT * FROM kit_claim_activities WHERE activity_id=?",
                     (activity_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "unknown_activity", "No kit claim activity with that identifier")
    return dict(row)


def _authorize(db, activity_id, audience):
    activity = _activity(db, activity_id)
    if activity["audience"] != audience:
        raise ServiceError(404, "unknown_activity", "No matching activity for the current audience")
    return activity


def _current_need(db, activity_id):
    row = db.execute("""
        SELECT * FROM kit_claim_need_revisions
        WHERE activity_id=? ORDER BY revision DESC LIMIT 1
    """, (activity_id,)).fetchone()
    if row is None:
        raise ServiceError(409, "needs_unpublished", "Publish the model requirements first")
    need = dict(row)
    return need, json.loads(need["required"])


def _pieces(db, activity_id, state=None):
    sql = "SELECT * FROM kit_claim_pieces WHERE activity_id=?"
    params = [activity_id]
    if state is not None:
        sql += " AND state=?"
        params.append(state)
    sql += " ORDER BY piece_id"
    return [dict(row) for row in db.execute(sql, params)]


def _order(db, order_id, audience=None):
    row = db.execute("SELECT * FROM kit_claim_orders WHERE order_id=?", (order_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "unknown_order", "No replenishment order with that identifier")
    order = dict(row)
    if audience is not None and order["audience"] != audience:
        raise ServiceError(404, "unknown_order", "No matching order for the current audience")
    order["shortage"] = json.loads(order["shortage"])
    return order


def _order_lines(db, order_id):
    rows = db.execute("""
        SELECT piece_id, model, reused, line_no FROM kit_claim_order_pieces
        WHERE order_id=? ORDER BY line_no
    """, (order_id,))
    return [dict(row) for row in rows]


def _order_view(db, order_id):
    order = _order(db, order_id)
    order["lines"] = _order_lines(db, order_id)
    order["issued_units"] = len(order["lines"])
    order["reused_units"] = sum(1 for line in order["lines"] if line["reused"])
    return order


# --------------------------------------------------------------------------- #
# 纯函数：当前缺口与配发计划（不依赖数据库，可独立单测）
# --------------------------------------------------------------------------- #
def reusable_pool(pieces):
    """可重新配齐的“套内余货”：在库且未被待签收补领单占用的实物。"""
    pool = {}
    for piece in pieces:
        if piece["state"] == "stock" and piece.get("held_by_order") is None:
            pool[piece["model"]] = pool.get(piece["model"], 0) + 1
    return pool


def issued_counts(pieces):
    """已领实物：已签收（issued）的数量，按型号统计。"""
    counts = {}
    for piece in pieces:
        if piece["state"] == "issued":
            counts[piece["model"]] = counts.get(piece["model"], 0) + 1
    return counts


def compute_shortage(required, pieces):
    """用“已领实物 + 套内余货”对照当前需求，得出仍需新出库的缺口。

    已领实物先冲抵需求；冲抵后仍缺的部分优先由套内余货补齐；
    余货也补不上的才是真正需要新出库的型号与数量。
    """
    held = reusable_pool(pieces)
    owned = issued_counts(pieces)
    shortage = {}
    for model in sorted(required):
        missing = max(0, required[model] - owned.get(model, 0))
        from_pool = min(missing, held.get(model, 0))
        remaining = missing - from_pool
        if remaining:
            shortage[model] = remaining
    return shortage


def plan_allocation(required, pieces):
    """生成配发计划：同一型号先复用退回余货（reused=1），再用未出库新货（reused=0）。

    能少补一件就少领一件：优先消化曾被领用、退回后回到库里的实物，
    尽量不动从未出库的新货。返回 (lines, shortage)：
    lines 为 (model, piece_id, reused) 列表，按型号与实物标识确定性排序；
    shortage 为池内库存仍补不齐的型号与数量。
    """
    pool = [p for p in pieces if p["state"] == "stock" and p.get("held_by_order") is None]
    by_model = {}
    for piece in pool:
        by_model.setdefault(piece["model"], []).append(piece)

    owned = issued_counts(pieces)
    lines = []
    shortage = {}
    for model in sorted(required):
        missing = max(0, required[model] - owned.get(model, 0))
        candidates = by_model.get(model, [])
        reusable = sorted((p for p in candidates if p.get("ever_issued")),
                          key=lambda p: p["piece_id"])
        fresh = sorted((p for p in candidates if not p.get("ever_issued")),
                       key=lambda p: p["piece_id"])
        chosen = (reusable + fresh)[:missing]
        for piece in chosen:
            lines.append((model, piece["piece_id"], 1 if piece.get("ever_issued") else 0))
        if len(chosen) < missing:
            shortage[model] = missing - len(chosen)
    return lines, dict(sorted(shortage.items()))


# --------------------------------------------------------------------------- #
# 活动与需求
# --------------------------------------------------------------------------- #
def open_activity(db, data):
    activity_id = token(data["activity_id"], "activity_id")
    audience = token(data["audience"], "audience")
    kit_quantity = integer(data["kit_quantity"], "kit_quantity", 1, 1000)
    now = instant(data["as_of"], "as_of")
    required = number_map(data["required"], "required", 1, 100)
    if sum(required.values()) > 300:
        raise ValueError("An activity can require at most three hundred pieces")
    if db.execute("SELECT 1 FROM kit_claim_activities WHERE activity_id=?",
                  (activity_id,)).fetchone():
        raise ServiceError(409, "activity_exists", "Activity identifiers cannot be reused")
    db.execute("INSERT INTO kit_claim_activities VALUES(?,?,?,?,?)",
               (activity_id, audience, kit_quantity, "open", now))
    db.execute("INSERT INTO kit_claim_need_revisions VALUES(?,?,?,?)",
               (activity_id, 1, encode(required), now))
    for seq in range(1, kit_quantity + 1):
        db.execute("INSERT INTO kit_claim_kits VALUES(?,?,0)", (activity_id, seq))
    return {"activity_id": activity_id, "audience": audience,
            "kit_quantity": kit_quantity, "revision": 1, "status": "open",
            "required": required}


def revise_requirements(db, data):
    """发布新版型号需求；status=closed 时同时结束活动。"""
    activity_id = token(data["activity_id"], "activity_id")
    audience = token(data["audience"], "audience")
    now = instant(data["as_of"], "as_of")
    activity = _authorize(db, activity_id, audience)
    if activity["status"] == "closed":
        raise ServiceError(409, "activity_closed", "Closed activities cannot change again")
    status = one_of(data.get("status", activity["status"]), "status", ACTIVITY_STATES)
    head, _ = _current_need(db, activity_id)
    if "required" in data:
        required = number_map(data["required"], "required", 1, 100)
        if sum(required.values()) > 300:
            raise ValueError("An activity can require at most three hundred pieces")
        db.execute("INSERT INTO kit_claim_need_revisions VALUES(?,?,?,?)",
                   (activity_id, head["revision"] + 1, encode(required), now))
    db.execute("UPDATE kit_claim_activities SET status=? WHERE activity_id=?",
               (status, activity_id))
    current, current_required = _current_need(db, activity_id)
    return {"activity_id": activity_id, "revision": current["revision"],
            "status": status, "required": current_required,
            "changed": "required" in data}


# --------------------------------------------------------------------------- #
# 实物入库
# --------------------------------------------------------------------------- #
def add_piece(db, data):
    activity_id = token(data["activity_id"], "activity_id")
    audience = token(data["audience"], "audience")
    piece_id = token(data["piece_id"], "piece_id")
    model = token(data["model"], "model")
    kit_seq = integer(data["kit_seq"], "kit_seq", 1, 1000)
    now = instant(data["as_of"], "as_of")
    _authorize(db, activity_id, audience)
    if not db.execute("SELECT 1 FROM kit_claim_kits WHERE activity_id=? AND kit_seq=?",
                      (activity_id, kit_seq)).fetchone():
        raise ServiceError(404, "unknown_kit", "kit_seq is outside the published kit quantity")
    if db.execute("SELECT 1 FROM kit_claim_pieces WHERE piece_id=?", (piece_id,)).fetchone():
        raise ServiceError(409, "piece_exists", "Piece identifiers cannot be reused")
    db.execute("INSERT INTO kit_claim_pieces"
               "(piece_id,activity_id,kit_seq,model,state,held_by_order,ever_issued,updated_at) "
               "VALUES(?,?,?,?, 'stock', NULL, 0, ?)",
               (piece_id, activity_id, kit_seq, model, now))
    return {"piece_id": piece_id, "activity_id": activity_id, "kit_seq": kit_seq,
            "model": model, "state": "stock"}


# --------------------------------------------------------------------------- #
# 补领单
# --------------------------------------------------------------------------- #
def create_replenish_order(db, data):
    activity_id = token(data["activity_id"], "activity_id")
    audience = token(data["audience"], "audience")
    order_id = token(data["order_id"], "order_id")
    now = instant(data["as_of"], "as_of")
    activity = _authorize(db, activity_id, audience)
    if activity["status"] != "open":
        raise ServiceError(409, "activity_closed", "Replenishment needs an open activity")
    if db.execute("SELECT 1 FROM kit_claim_orders WHERE order_id=?", (order_id,)).fetchone():
        raise ServiceError(409, "order_exists", "Order identifiers cannot be reused")
    need, required = _current_need(db, activity_id)
    pieces = _pieces(db, activity_id)
    lines, shortage = plan_allocation(required, pieces)
    if not lines:
        # 一件都配不出来：没有可出库实物，不建单，把缺口交回运营侧。
        if shortage:
            raise ServiceError(409, "insufficient_stock",
                               "No owned or pool piece can cover any current requirement")
        raise ServiceError(409, "nothing_to_issue", "Current requirements are already covered")
    db.execute("INSERT INTO kit_claim_orders VALUES(?,?,?,?,?,?,?,?)",
               (order_id, activity_id, audience, need["revision"], "pending",
                encode(shortage), now, None))
    for line_no, (model, piece_id, reused) in enumerate(lines, 1):
        db.execute("INSERT INTO kit_claim_order_pieces VALUES(?,?,?,?,?)",
                   (order_id, piece_id, model, reused, line_no))
        # 占用库存：待签收期间该实物不能被另一张补领单再次配发（不重复出库）。
        updated = db.execute(
            "UPDATE kit_claim_pieces SET held_by_order=?, updated_at=? "
            "WHERE piece_id=? AND state='stock' AND held_by_order IS NULL",
            (order_id, now, piece_id)).rowcount
        if updated != 1:
            raise ServiceError(409, "piece_unavailable", "A selected piece is no longer available")
    return _order_view(db, order_id)


def sign_replenish_order(db, data):
    """签收补领单。重试不重复出库；快照失效（配不齐或会多发）则停用。"""
    order_id = token(data["order_id"], "order_id")
    audience = token(data["audience"], "audience")
    now = instant(data["as_of"], "as_of")
    order = _order(db, order_id, audience)
    if order["state"] == "signed":
        # 已签收：幂等回读快照，不再二次出库。
        return _order_view(db, order_id)
    if order["state"] == "deactivated":
        raise ServiceError(409, "order_deactivated", "The order was stopped and cannot be signed")

    lines = _order_lines(db, order_id)
    pieces = {p["piece_id"]: p for p in _pieces(db, order["activity_id"])}
    # 并发校验：快照里每件实物仍在库、仍归本单占用，才算配得齐且不会重复发。
    for line in lines:
        piece = pieces.get(line["piece_id"])
        if piece is None or piece["state"] != "stock" or piece["held_by_order"] != order_id:
            _deactivate(db, order_id, now)
            raise _deactivated_rejection(
                "A signed-away piece broke the snapshot; the order is stopped")
    # 不会多发：本单配发后，任一型号已领数量不超过当前需求。
    # 待签收行尚未进入 issued 统计，需把本单全部行计入签收后的预测数量。
    _, required = _current_need(db, order["activity_id"])
    projected = issued_counts(pieces.values())
    for line in lines:
        projected[line["model"]] = projected.get(line["model"], 0) + 1
    over = any(projected.get(model, 0) > amount for model, amount in required.items())
    if over:
        _deactivate(db, order_id, now)
        raise _deactivated_rejection(
            "Signing would over-issue against current requirements; the order is stopped")
    # 照单签收：逐件出库，并标记为曾被领用（退回后即可作为余货复用）。
    for line in lines:
        db.execute("UPDATE kit_claim_pieces SET state='issued', held_by_order=NULL, "
                   "ever_issued=1, updated_at=? WHERE piece_id=?", (now, line["piece_id"]))
    db.execute("UPDATE kit_claim_orders SET state='signed', signed_at=? WHERE order_id=?",
               (now, order_id))
    return _order_view(db, order_id)


def _deactivate(db, order_id, now):
    db.execute("UPDATE kit_claim_orders SET state='deactivated' WHERE order_id=?", (order_id,))
    # 停用释放占用，库存回归可配发池。
    db.execute("UPDATE kit_claim_pieces SET held_by_order=NULL, updated_at=? "
               "WHERE held_by_order=?", (now, order_id))


def _deactivated_rejection(message):
    """停用已在当前事务内落库，提交后再把拒绝返回给调用方。"""
    return CommittedRejection(ServiceError(409, "order_deactivated", message))


def read_order(db, data):
    """签收单回读：始终返回建单时的配发快照，不随后续改型变化。"""
    order_id = token(data["order_id"], "order_id")
    audience = token(data["audience"], "audience")
    return _order_view(db, _order(db, order_id, audience)["order_id"])


# --------------------------------------------------------------------------- #
# 退回与整套释放
# --------------------------------------------------------------------------- #
def return_piece(db, data):
    activity_id = token(data["activity_id"], "activity_id")
    audience = token(data["audience"], "audience")
    piece_id = token(data["piece_id"], "piece_id")
    now = instant(data["as_of"], "as_of")
    _authorize(db, activity_id, audience)
    row = db.execute("SELECT * FROM kit_claim_pieces WHERE activity_id=? AND piece_id=?",
                     (activity_id, piece_id)).fetchone()
    if row is None:
        raise ServiceError(404, "unknown_piece", "No matching piece for the activity")
    piece = dict(row)
    if piece["state"] != "issued":
        raise ServiceError(409, "piece_not_issued", "Only issued pieces can be returned")
    db.execute("UPDATE kit_claim_pieces SET state='stock', held_by_order=NULL, "
               "updated_at=? WHERE piece_id=?", (now, piece_id))
    released_kit = _maybe_release_kit(db, activity_id, piece["kit_seq"])
    return {"piece_id": piece_id, "activity_id": activity_id, "kit_seq": piece["kit_seq"],
            "model": piece["model"], "state": "stock", "kit_released": released_kit}


def _maybe_release_kit(db, activity_id, kit_seq):
    """整套到齐（该 kit 全部实物退回在库）才腾出整套库存。"""
    outstanding = db.execute("""
        SELECT count(*) FROM kit_claim_pieces
        WHERE activity_id=? AND kit_seq=? AND state!='stock'
    """, (activity_id, kit_seq)).fetchone()[0]
    kit = db.execute("SELECT released FROM kit_claim_kits WHERE activity_id=? AND kit_seq=?",
                     (activity_id, kit_seq)).fetchone()
    if outstanding == 0 and kit is not None and kit["released"] == 0:
        db.execute("UPDATE kit_claim_kits SET released=1 WHERE activity_id=? AND kit_seq=?",
                   (activity_id, kit_seq))
        return True
    return False


# --------------------------------------------------------------------------- #
# 查询
# --------------------------------------------------------------------------- #
def activity_status(db, data):
    activity_id = token(data["activity_id"], "activity_id")
    audience = token(data["audience"], "audience")
    now = instant(data["as_of"], "as_of")
    activity = _authorize(db, activity_id, audience)
    need, required = _current_need(db, activity_id)
    pieces = _pieces(db, activity_id)
    kits = [dict(row) for row in db.execute(
        "SELECT kit_seq, released FROM kit_claim_kits WHERE activity_id=? ORDER BY kit_seq",
        (activity_id,))]
    return {
        "activity_id": activity_id,
        "status": activity["status"],
        "need_revision": need["revision"],
        "required": required,
        "issued": issued_counts(pieces),
        "pool": reusable_pool(pieces),
        "shortage": compute_shortage(required, pieces),
        "kits_total": len(kits),
        "kits_released": sum(1 for kit in kits if kit["released"]),
        "as_of": now,
    }
