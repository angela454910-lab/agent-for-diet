"""模型目录：白名单 + 单价。

一个数据结构同时干两件事，是刻意的——「哪些模型能调」和「调一次多少钱」本来就是同一份配置的两面，
分成两处维护早晚会不一致（新加了模型忘了加单价，成本就悄悄记成 0）。
"""

from dataclasses import dataclass

from ..config import ModelSpec, Settings
from ..errors import ModelNotAllowedError
from .auth import Principal


@dataclass(frozen=True)
class ModelCatalog:
    specs: tuple[ModelSpec, ...]
    default_model: str
    currency: str = "CNY"

    @classmethod
    def from_settings(cls, settings: Settings) -> "ModelCatalog":
        specs = list(settings.model_specs)
        if settings.llm_fake and not any(spec.name == "fake-model" for spec in specs):
            # 假上游模式下保证 fake-model 一定在白名单里，否则自测链路会被自己拦住
            specs.append(ModelSpec(name="fake-model"))
        return cls(specs=tuple(specs), default_model=settings.llm_model, currency=settings.cost_currency)

    @property
    def _by_name(self) -> dict[str, ModelSpec]:
        return {spec.name: spec for spec in self.specs}

    def names(self) -> list[str]:
        return [spec.name for spec in self.specs]

    def visible_to(self, principal: Principal) -> list[ModelSpec]:
        """这把密钥能看到的模型。`/v1/models` 用它，避免把整个目录暴露给受限密钥。"""
        if principal.allowed_models is None:
            return list(self.specs)
        return [spec for spec in self.specs if spec.name in principal.allowed_models]

    def resolve(self, requested: str | None, principal: Principal) -> ModelSpec:
        """把「请求里想用的模型」解析成一个白名单内的 ModelSpec。

        两道关卡，错误提示分开给：
        1. 模型在不在目录里 —— 不在就是名字写错了，把全部可选项列出来
        2. 这把密钥有没有权限用它 —— 在目录里但没授权，只列出它被授权的模型
        """
        name = (requested or self.default_model).strip()
        if not name:
            raise ModelNotAllowedError(
                "没指定模型，且服务端没配默认模型",
                available_models=self.names(),
            )

        spec = self._by_name.get(name)
        if spec is None:
            raise ModelNotAllowedError(
                f"模型 {name!r} 不在白名单里",
                available_models=self.names(),
            )

        if principal.allowed_models is not None and name not in principal.allowed_models:
            allowed = [item.name for item in self.visible_to(principal)]
            raise ModelNotAllowedError(
                f"当前密钥（{principal.key_id}）没有调用 {name!r} 的权限",
                available_models=allowed,
            )
        return spec

    def cost(self, spec: ModelSpec, prompt_tokens: int, completion_tokens: int) -> float:
        return spec.cost(prompt_tokens, completion_tokens)

    def describe(self, principal: Principal) -> list[dict[str, object]]:
        return [
            {
                "id": spec.name,
                "object": "model",
                "prompt_price_per_1m": spec.prompt_price,
                "completion_price_per_1m": spec.completion_price,
                "price_currency": self.currency,
            }
            for spec in self.visible_to(principal)
        ]
