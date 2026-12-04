# yangyang-toolshare-kit-packing

活动器材套件推荐与共享库存。服务接收共享工具活动套件相关操作，输出含替代方案和库存保留的器材领取单。业务规则、数据对象及变化见 [业务说明](DOMAIN.md)。

## 本地运行

```sh
python3 --version
python3 -m unittest
python3 -m service actions
python3 -m service --db state/demo.sqlite3 demo
python3 -m service --db state/demo.sqlite3 audit
python3 -m service --db state/demo.sqlite3 serve
```

使用 Python 3.11.2。CLI、HTTP 服务和测试仅依赖标准库。已有 pytest 的环境可直接执行 `pytest -q`。

## 容器

```sh
docker compose up -d --build --wait
docker compose exec api python3 -m service demo
docker compose exec api python3 -m service audit
docker compose down
```

Compose 默认绑定本机端口 19507，命名卷保留数据库。查看 [HTTP 接口](docs/API.md)、[运维说明](docs/OPERATIONS.md)与[业务演示](docs/SCENARIO.md)。

## 分批领用与补领单

器材分批领取、活动改型后续领、补领单快照与停用、退回腾整套库存的独立流程见
[分批领用说明](docs/KIT_CLAIM.md)，领域代码在 `service/domain/kit_claim.py`，
演示夹具为 `fixtures/claim_demo.json`。相关测试：

```sh
python3 -m unittest tests.test_kit_claim_plan tests.test_kit_claim_flow tests.test_kit_claim_scenario
```
