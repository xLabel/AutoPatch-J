"""模型及 HTTP 客户端资源，不拥有事件循环或业务任务。"""

import openai
from pydantic_ai import models

from autopatch_j import lifecycle
from autopatch_j.llm import context_window


class ModelConnection:
    """模型连接由项目会话取得并关闭，不重复关闭客户端。"""

    def __init__(
        self,
        model: models.Model,
        profile: context_window.ModelContextProfile,
        client: openai.AsyncOpenAI | None = None,
    ) -> None:
        self.model = model
        self.profile = profile
        self.client = client
        self.closed = False

    async def aclose(self) -> None:
        """关闭客户端；重复调用无副作用。"""
        if self.closed:
            return
        self.closed = True
        if self.client is not None:
            await lifecycle.finish_io(self.client.close())
