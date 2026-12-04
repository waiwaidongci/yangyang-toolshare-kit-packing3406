"""分批领用流程的入口点注册，独立于既有的整套推荐流程。"""
from . import kit_claim as claims


def configure(db):
    claims.configure(db)


ACTIONS = {
    "open-claim-activity": claims.open_activity,
    "revise-claim-requirements": claims.revise_requirements,
    "add-claim-piece": claims.add_piece,
    "create-replenish-order": claims.create_replenish_order,
    "sign-replenish-order": claims.sign_replenish_order,
    "read-replenish-order": claims.read_order,
    "return-claim-piece": claims.return_piece,
    "claim-activity-status": claims.activity_status,
}

# 建单、需求发布与签收通过请求级幂等键重放；读取与退回保持每次按最新状态校验。
REPLAY_ACTIONS = {
    "open-claim-activity",
    "revise-claim-requirements",
    "add-claim-piece",
    "create-replenish-order",
    "sign-replenish-order",
}
