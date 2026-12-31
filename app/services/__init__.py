"""业务服务层：网关的策略与记账都在这里，不碰 HTTP、不碰上游协议。

- auth      三层凭证（用户层 token / 项目层 sk- / 上游根密钥）与 Principal 归一
- keystore  api_keys 表读写，只存哈希
- catalog   模型白名单 + 单价
- usage     用量记账、配额判定、汇总
- cost      成本日志
- chat      把上面几样编排成「一次对话补全」，供网关路由与直连路由共用
"""
