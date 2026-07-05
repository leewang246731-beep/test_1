import os
import copy
import traceback
import time
import threading
from loguru import logger
from agent.llm.llm import OpenAICompatibleLLM
from tavily import TavilyClient
from agent.post import Post
import json


class RateLimiter:
    """
    简单的令牌桶速率限制器
    用于控制API请求频率，避免触发429错误
    """
    def __init__(self, max_qps: float = 15.0):
        """
        初始化速率限制器
        
        Args:
            max_qps: 最大每秒请求数，默认15 QPS
        """
        self.max_qps = max_qps
        self.min_interval = 1.0 / max_qps  # 最小请求间隔（秒）
        self.last_request_time = 0
        self.lock = threading.Lock()
        logger.info(f"速率限制器已初始化: 最大QPS={max_qps}, 最小间隔={self.min_interval:.3f}秒")
    
    def acquire(self):
        """
        获取请求许可，如果频率超限则等待
        
        Returns:
            float: 实际等待的时间（秒）
        """
        with self.lock:
            current_time = time.time()
            time_since_last = current_time - self.last_request_time
            
            if time_since_last < self.min_interval:
                wait_time = self.min_interval - time_since_last
                logger.debug(f"速率限制：需要等待 {wait_time:.3f} 秒")
                time.sleep(wait_time)
                self.last_request_time = time.time()
                return wait_time
            else:
                self.last_request_time = current_time
                return 0.0


# 全局速率限制器实例（单例模式）
_web_search_rate_limiter = None

def get_web_search_rate_limiter(max_qps: float = None) -> RateLimiter:
    """
    获取全局Web搜索速率限制器实例
    
    Args:
        max_qps: 最大QPS，如果为None则从环境变量读取或使用默认值
        
    Returns:
        RateLimiter: 速率限制器实例
    """
    global _web_search_rate_limiter
    
    if _web_search_rate_limiter is None:
        if max_qps is None:
            # 从环境变量读取，默认为12 QPS（留有余量）
            max_qps = float(os.getenv("WEB_SEARCH_MAX_QPS", "12"))
        _web_search_rate_limiter = RateLimiter(max_qps=max_qps)
    
    return _web_search_rate_limiter

class Agent:
    step_prompt = """{prompt}"""
    def __init__(self, model_id="qwen2.5-72b-instruct"):
        self.llm = OpenAICompatibleLLM(model_id=model_id)

    def __call__(self, prompt):
        response = self.llm.generate_response(prompt)
        return response

    def set_step_prompt(self, prompt):
        self.step_prompt = prompt

    def step(self, **kwargs):
        step_prompt = self.prompt_format(self.step_prompt, **kwargs)
        response = ""
        for _ in range(3):
            try:
                response = self(step_prompt)
                response = self.post_process(response)
                break
            except Exception as e:
                logger.error(f"大模型调用错误：{e}\n{traceback.format_exc()}")
                continue
        return response

    def post_process(self, response):
        return response

    def prompt_format(self, prompt, **kwargs):
        prompt_ = copy.deepcopy(prompt)
        for k in kwargs.keys():
            rep = "{"+k+"}"
            prompt_ = prompt_.replace(rep, str(kwargs[k]))
        return prompt_


class JsonAgent(Agent):
    def __init__(self, model_id="qwen2.5-72b-instruct", keys=None):
        super().__init__(model_id)
        self.keys = keys

    def post_process(self, response):
        result = json.loads(Post.extract_pattern(response, pattern="json"))
        if not self.keys:
            return result
        return self.keys(**result)


class WebSearchAgent(Agent):
    def __init__(self):
        self.tavily_client = TavilyClient(api_key=os.getenv("TAVILY_API_KEY"))

    def step(self, prompt, **kwargs):
        rate_limiter = get_web_search_rate_limiter()

        for attempt in range(3):
            try:
                wait_time = rate_limiter.acquire()
                if wait_time > 0:
                    logger.debug(f"速率限制等待: {wait_time:.3f}秒")

                response = self.tavily_client.search(
                    query=prompt,
                    max_results=kwargs.get("count", 10),
                    include_answer=False
                )
                return self.post_process(response)
            except Exception as e:
                error_msg = str(e)
                logger.error(f"Web搜索错误（尝试 {attempt + 1}/3）：{e}\n{traceback.format_exc()}")

                if "429" in error_msg or "rate" in error_msg.lower():
                    wait_time = 5 * (attempt + 1)
                    logger.warning(f"检测到速率限制错误，等待 {wait_time} 秒后重试...")
                    time.sleep(wait_time)
                elif attempt < 2:
                    time.sleep(2)
                continue
        return None

    def post_process(self, response):
        if response is None:
            raise Exception("Web搜索结果为空")

        results = response.get("results", [])
        if not results:
            raise Exception("Web搜索没有返回任何结果")

        processed_pages = []
        for item in results:
            if isinstance(item, dict):
                processed_pages.append({
                    "snippet": item.get("content", ""),
                    "title": item.get("title", ""),
                    "url": item.get("url", "")
                })

        if not processed_pages:
            raise Exception("Web搜索结果格式错误")

        return processed_pages


if __name__ == '__main__':
    agent = WebSearchAgent()
    response = agent.step(prompt="稳定币", count=10)
    logger.info(response)
