"""个性化减脂饮食规划 Agent —— 后端应用包。

目录约定：

    app/
      main.py         应用工厂：装配中间件、注册路由、管理上游客户端生命周期
      config.py       Settings，全部配置的唯一来源
      schemas.py      Pydantic 请求/响应模型
      context.py      请求级 ContextVar（叶子模块，谁都能 import）
      errors.py       统一错误体 + 网关异常（叶子模块）
      tokens.py       token 数量估算（叶子模块）
      routes/         HTTP 层：只做参数绑定与响应形态选择
      middlewares/    横切关注点：request_id、认证、限流、异常翻译
      services/       业务策略与记账：auth / keystore / catalog / usage / cost / chat
      clients/        外部依赖客户端：真上游、假上游
      storage/        SQLite 连接与表结构

依赖方向只能是 routes/middlewares → services → clients/storage → 叶子模块，不许反向。
"""
